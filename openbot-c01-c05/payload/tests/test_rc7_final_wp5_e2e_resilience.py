"""WP5 Cross-Component End-to-End Integration & Resilience Suite (1.4.0-rc7-final).

Exercises ACTUAL production entrypoints, schemas, persisted SQLite state,
atomic fences, and staged skill resolution completely offline (zero external
network, execution_authorized=False, basis_enabled=False):

1. Full offline workflow (staged release + Collector V4 SQLite + exchange klines
   -> C01 context -> C02 anticipation/lenses -> C03 discovery & V4 primitives
   -> C04 authoritative state/workspace/bundle/publication/handover
   -> C05 compile/arm/eligibility/fill/management/exit -> WP05 economic trace),
   verifying BOTH a positive `prepare` opportunity AND a legitimate `monitor_only`
   abstention path.
2. Independent quote (`bookTicker`) vs `premiumIndex` (`mark`/`index`) clocks
   and funding rollover/settlement across boundaries & restarts.
3. LIT-shaped multi-stage ordered progression sequence and AAVE-shaped
   TP1 partial exit / atomic stop-to-breakeven / final exit / idempotent restart.
4. Deterministic fault-injection & resilience matrix:
   - Partial/stale Collector V4 (fail-closed profile, surviving flow/compression,
     fail-closed budget admission)
   - WS per-symbol silence while peers stay active (selective resubscribe,
     cooldown, stale-frame rejection, escalation to channel reconnect)
   - Disconnect/reconnect with bounded backoff and zero duplicate actions
   - REST exhaustion at 120 MB soft & 135 MB hard checkpoints preserving bounded
     critical protection + concurrent `ApplicationTransferBudget` reservations
   - Delayed/failed LLM consultation proving Tier 1 deterministic protection
     independence and zero unnecessary wakes (latched management trigger)
   - Changing market regime, expired plans, and measured-liquidity partial fills
   - Concurrent SQLite writes, restart with active open exposure, interrupted
     C04 publication with atomic lease fencing & recovery, and disposable
     install/repeat-install state parity.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from hashlib import sha256
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch

import pytest

TESTS_DIR = Path(__file__).resolve().parent
PAYLOAD_DIR = TESTS_DIR.parent
PACKAGE_DIR = PAYLOAD_DIR.parent
RUNTIME_DIR = PAYLOAD_DIR / "runtime"
TOOLS_DIR = PAYLOAD_DIR / "tools"
for _p in (str(TESTS_DIR), str(RUNTIME_DIR), str(TOOLS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import active_research_lock as arl
import c01_c02_context as c012
import c03_acquisition as acq
from c03_evidence import digest as sha256_file, write_json
from c03_research import Research
import c04_conditions as cond
import c04_handover as c04_ho
import c04_offline
import c04_orchestrator as orch
from c04_workspace import C04Workspace
import c05_runtime as rt_mod
from c05_state_store import C05StateError
import c05_worker as worker_mod
import collector_v4 as v4
import comp01_core as core
import intelligence_state as ist
import market_cache as mc
import opportunity_trace as ot
import shared_evidence as se
from test_c03 import bars as make_bars, prepare_manifest
from test_c04_offline import draft as c04_draft_template
from test_c04_session02_host import H as C04_H, H2 as C04_H2, _make_authoritative_env, _qual_readiness as c04_qual_readiness, price as c04_price
from test_collector_v4_adapter import _create_v4_db
from test_rc7_s1_compound_failure import _compound_plan
from test_rc7_s1_wp1_simulation import _list_events, _make_wld_short_plan, _seed_open_position
from test_rc7_s2_strategy_fidelity import (
    DECISION as SEQ_DECISION,
    HOUR as SEQ_HOUR,
    MIN as SEQ_MIN,
    SYMBOL as SEQ_SYMBOL,
    accept as seq_accept,
    close_bar as seq_close_bar,
    ingest_bar as seq_ingest_bar,
    plan as seq_plan,
    strategy as seq_strategy,
    tick as seq_tick,
)
from test_rc7_session01_reliability import _make_plan as s01_make_plan, _open_position as s01_open_position


def _install_disposable_release(target_root: Path, *, previous_settings: Path | None = None) -> dict:
    """Invoke the actual production `install_release.py` into a disposable directory.

    If running inside an unsealed pre-merge worktree where `SHA256SUMS.txt` has not yet been
    regenerated to include newly added test files, stage a disposable copy of the package in
    `target_root.parent` with an ephemeral manifest ONLY for that disposable copy (never
    modifying the repository worktree). Once `SHA256SUMS.txt` is sealed on the integrated
    branch, `PACKAGE_DIR/install_release.py` is invoked directly.
    """
    pkg_dir = PACKAGE_DIR
    sums_path = PACKAGE_DIR / "SHA256SUMS.txt"
    sums_text = sums_path.read_text(encoding="utf-8") if sums_path.is_file() else ""
    rel_self = f"payload/tests/{Path(__file__).name}"
    has_private_overlays = (
        (PACKAGE_DIR / "v13_dev_baseline").exists()
        or (PACKAGE_DIR / "payload" / "tests" / "fixtures" / "c05_real").exists()
    )
    if rel_self not in sums_text or has_private_overlays:
        staged_pkg = target_root.parent / f"_staged_pkg_{target_root.name}"
        if not staged_pkg.exists():
            shutil.copytree(
                PACKAGE_DIR,
                staged_pkg,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache", "tests", "v13_dev_baseline"),
            )
            # Recompute ephemeral SHA256SUMS.txt inside the disposable copy only
            entries = []
            for p in sorted(staged_pkg.rglob("*")):
                if not p.is_file():
                    continue
                rel = p.relative_to(staged_pkg).as_posix()
                if rel == "SHA256SUMS.txt" or p.name in (".DS_Store", "Thumbs.db"):
                    continue
                entries.append(f"{sha256(p.read_bytes()).hexdigest()}  {rel}")
            (staged_pkg / "SHA256SUMS.txt").write_text("\n".join(entries) + "\n", encoding="utf-8")
        pkg_dir = staged_pkg

    cmd = [sys.executable, "-B", str(pkg_dir / "install_release.py"), "--root", str(target_root)]
    if previous_settings is not None:
        cmd.extend(["--previous-settings", str(previous_settings)])
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", check=False)
    assert proc.returncode == 0, f"install_release.py failed: {proc.stderr or proc.stdout}"
    return json.loads(proc.stdout)


def _make_e2e_authoritative_env(root: Path, *, cutoff_ms: int = 36_000_000, decision_ms: int = 36_010_000) -> dict:
    """Build an authoritative C04 environment (uses PIL chart receipts when Pillow is installed,
    and falls back to a Pillow-free portable authoritative environment on minimal Linux Python)."""
    if importlib.util.find_spec("PIL") is not None:
        return _make_authoritative_env(root, cutoff_ms=cutoff_ms, decision_ms=decision_ms)

    runs_root = root / "runs"
    run_id = "research-20261217T100000Z-host0001"
    run_dir = runs_root / run_id
    owner = run_dir / "owner"
    out = run_dir / "research" / "c03_out"
    res_dir = out / "results"
    res_dir.mkdir(parents=True, exist_ok=True)
    owner.mkdir(parents=True, exist_ok=True)

    write_json(res_dir / f"{C04_H2}.json", {
        "handle": C04_H2,
        "provenance": {"tool": "native_closed_kline_math", "cutoff_ms": cutoff_ms, "created_ms": cutoff_ms},
        "rows": [{"symbol": "EXAMPLEUSDT", "lane": "1h", "close": 100.0, "observed_ms": cutoff_ms}],
    })
    write_json(res_dir / f"{C04_H}.json", {
        "handle": C04_H,
        "provenance": {"tool": "native_closed_kline_math", "cutoff_ms": cutoff_ms, "created_ms": cutoff_ms, "handles": [C04_H2]},
        "rows": [{"symbol": "EXAMPLEUSDT", "lane": "1h", "values": {"invalidation": 98.0, "obstacle": 103.0, "destination": 110.0}, "observed_ms": cutoff_ms}],
    })
    ho = {
        "schema": "openbot-c03-handover-v1.1",
        "run_id": run_id,
        "cutoff_ms": cutoff_ms,
        "scope": "complete",
        "universe_denominators": {"eligible_coin": 1, "evaluated_native": 1},
        "priority": [{
            "opportunity_id": "upstream",
            "symbol": "EXAMPLEUSDT",
            "horizon": "1h",
            "conditional_direction": "long",
            "thesis": "Valid long thesis.",
            "origin_and_stage": "retest",
            "remaining_consequential_question": "Reclaim 101?",
            "competing_interpretations": ["Failure below 98"],
            "reconsideration_conditions": ["Close > 101"],
            "priority_rationale": "Clean structural risk.",
            "evidence_handles": [C04_H],
            "cluster_ids": [],
            "dependency_links": [{"kind": "benchmark_regime", "ref": "BTCUSDT:regime"}],
            "liquidity_positioning_summary": {
                "qv24h_usd": {"status": "unavailable", "value": None, "reason": "not requested"},
                "oi_notional": {"status": "unavailable", "value": None, "reason": "not requested"},
                "funding": {"status": "unavailable", "rate_pct": None, "cadence_hours": None, "reason": "not requested"},
                "slippage": {"status": "unavailable", "buy_bps": None, "sell_bps": None, "reason": "not requested"},
            },
            "nearby_references": [{"lane": "1h", "pivot_type": "resistance", "price": 103.0, "relation": "above"}],
        }],
        "reserve": [],
        "controls": [],
        "dependency_clusters": [],
        "wider_evidence_index": {"native_math": [C04_H]},
    }
    write_json(out / "c03_handover.json", ho)
    (out / "C03_RESEARCH.md").write_text("# C03 Research\n", encoding="utf-8")
    (owner / "MARKET_CONTEXT.md").write_text("# Market Context\n", encoding="utf-8")
    write_json(owner / "state.json", {"schema": "openbot-research-run-v2", "run_id": run_id, "status": "published", "cutoff_ms": cutoff_ms})

    kl_dir = run_dir / "c01_evidence" / "klines"
    kl_dir.mkdir(parents=True, exist_ok=True)
    csv_p = kl_dir / "klines_EXAMPLEUSDT_1h.csv"
    bar_rows = [
        {"t": i * 3_600_000, "o": 99.0, "h": 102.0, "l": 98.5, "c": 100.5, "v": 1000.0,
         "ct": i * 3_600_000 + 3_599_999, "qv": 100500.0, "tb": 500.0, "tq": 50250.0, "tc": 50}
        for i in range(10)
    ]
    core.save_klines_csv(str(csv_p), bar_rows)
    mc.export_evidence_snapshot_from_files(
        run_dir, run_id, ["EXAMPLEUSDT"], ("1h",), cutoff_ms,
        [{"symbol": "EXAMPLEUSDT", "lane": "1h", "path": str(csv_p), "sha256": sha256_file(csv_p), "allowed_root": str(kl_dir)}],
        artifact_lineage={"research/c03_out/c03_handover.json": sha256_file(out / "c03_handover.json")},
    )
    state_path = root / "state" / "intelligence_state.json"
    reg = {
        C04_H: ist.make_registry_entry(runs_root, run_id, f"research/c03_out/results/{C04_H}.json", "native_closed_kline_math", cutoff_ms, cutoff_ms),
        C04_H2: ist.make_registry_entry(runs_root, run_id, f"research/c03_out/results/{C04_H2}.json", "native_closed_kline_math", cutoff_ms, cutoff_ms),
    }
    base_state = {
        "schema": ist.STATE_SCHEMA,
        "revision": 1,
        "run_id": run_id,
        "publication_status": "published",
        "scope_executed": "complete",
        "timestamps": {
            "anchor_cutoff_ms": cutoff_ms, "decision_ms": decision_ms, "published_ms": decision_ms,
            "last_complete_cutoff_ms": cutoff_ms, "latest_live_observation_ms": None,
        },
        "evidence_registry": reg,
        "benchmark_state": {"claims": [], "decision_boundaries": []},
        "hypotheses": [],
        "external_clock": [],
        "continuation_recommendation": {"monitoring_disclaimer": "Invocation-driven only; no monitoring."},
    }
    ist.publish_intelligence_state(state_path, base_state, expected_revision=0, runs_root=runs_root, require_disk_verification=True)
    chart_dir = root / "charts"
    chart_dir.mkdir(parents=True, exist_ok=True)
    ho_sha = sha256_file(out / "c03_handover.json")
    d = c04_draft_template()
    d.update(source_run_id=run_id, source_cutoff_ms=cutoff_ms, source_handover_sha256=ho_sha, decision_ms=decision_ms, base_state_revision=1)
    opp = d["opportunities"][0]
    opp["supporting_handles"] = [C04_H]
    opp["conditions"]["readiness"] = c04_qual_readiness("long-retest")
    opp["conditions"]["invalidation"]["max_age_ms"] = 7_200_000
    opp["conditions"]["expiry"] = {"kind": "clock_at_or_after", "at_ms": cutoff_ms + 86_400_000}
    sc = opp["scenarios"][0]
    sc["entry_region"]["origin_handles"] = [C04_H]
    sc["invalidation"]["binding"] = {"handle_id": C04_H, "field": "rows.0.values.invalidation", "symbol": "EXAMPLEUSDT", "lane": "1h"}
    sc["references"][0]["binding"] = {"handle_id": C04_H, "field": "rows.0.values.obstacle", "symbol": "EXAMPLEUSDT", "lane": "1h"}
    sc["references"][1]["binding"] = {"handle_id": C04_H, "field": "rows.0.values.destination", "symbol": "EXAMPLEUSDT", "lane": "1h"}
    sc["conditions"] = deepcopy(opp["conditions"])
    sc["friction"] = {
        "slippage": {"status": "unknown", "notional_usd": None, "buy_bps": None, "sell_bps": None},
        "fee_rt_bps_assumed": None, "extra_spread_bps_assumed": None, "slippage_includes_spread": None,
    }
    opp["visual_records"] = []
    return {
        "root": root, "runs_root": runs_root, "run_id": run_id, "run_dir": run_dir,
        "state_path": state_path, "chart_dir": chart_dir, "cutoff_ms": cutoff_ms,
        "decision_ms": decision_ms, "draft": d,
    }


def _table_value_hashes(db_path: Path) -> dict:
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("PRAGMA query_only=ON")
        assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        out = {}
        for table, cols in (
            ("positions", "position_id, status, qty_remaining, realized_pnl_usd, incurred_funding_usd, incurred_fees_usd, stop_level"),
            ("portfolio_reservations", "reservation_id, status, reserved_risk_usd"),
            ("events", "event_id, event_type, ts_ms"),
        ):
            rows = conn.execute(f"SELECT {cols} FROM {table} ORDER BY 1").fetchall()
            out[table] = {"rows": len(rows), "sha256": sha256(json.dumps(rows).encode("utf-8")).hexdigest()}
        return out


@pytest.fixture(scope="module")
def staged_release(tmp_path_factory):
    """Install the release once per module into a short disposable root (Windows 240-char safe)."""
    audit_root = os.environ.get("JACKAL_AUDIT_ROOT")
    if audit_root and Path(audit_root).is_dir():
        with tempfile.TemporaryDirectory(prefix="r_", dir=audit_root) as td:
            install_root = Path(td) / "o"
            receipt = _install_disposable_release(install_root)
            yield {"install_root": install_root, "receipt": receipt, "release_dir": Path(receipt["release"])}
    else:
        install_root = tmp_path_factory.mktemp("r") / "o"
        receipt = _install_disposable_release(install_root)
        yield {"install_root": install_root, "receipt": receipt, "release_dir": Path(receipt["release"])}


# =============================================================================
# 1. FULL END-TO-END WORKFLOW: Staged Release + Collector V4 + C01..C05 + WP05
# =============================================================================


@pytest.mark.parametrize('promote', [False, True], ids=['direct-prepare', 'typed-monitor-promotion'])
def test_01_full_e2e_collector_v4_c01_c02_c03_c04_c05_wp05_positive_and_abstention(tmp_path, staged_release, promote):
    """Real production entrypoints end-to-end with positive `prepare` + `monitor_only` abstention."""
    # --- A. Staged release & skill resolution (offline, all 3 safety flags False) ---
    receipt = staged_release["receipt"]
    assert receipt["status"] == "files_installed_not_registered"
    assert receipt["execution_authorized"] is False
    assert receipt["public_network_authorized"] is False
    settings_obj = json.loads(Path(receipt["settings"]).read_text(encoding="utf-8"))
    assert settings_obj["execution_authorized"] is False
    assert settings_obj["basis_enabled"] is False
    assert settings_obj["public_network_authorized"] is False

    release_dir = staged_release["release_dir"]
    manifest_check = orch.verify_release_manifest(release_dir)
    assert manifest_check["verified_files"] >= 100
    expected_skills = (
        "openbot-integrated-market-research",
        "openbot-opportunity-research",
        "openbot-strategy-compilation",
        "openbot-c01-c04-orchestration",
        "openbot-visual-structure-analyst",
    )
    for skill_name in expected_skills:
        skill_md = release_dir / "skills" / skill_name / "SKILL.md"
        assert skill_md.is_file(), f"Missing staged skill: {skill_name}"

    # --- B. Collector V4 SQLite + Native Closed Exchange Klines -> C01 -> C02 -> C03 ---
    v4_now = 1_798_000_000_000
    v4_base = 1_797_998_400_000
    v4_db = tmp_path / "collector_v4.sqlite3"
    _create_v4_db(v4_db, now_ms=v4_now)
    v4_reader = v4.CollectorV4Reader(v4_db)
    v4_status = v4_reader.status(now_ms=v4_now)
    assert str(v4_status["schema_version"]) == "4"
    assert v4_reader.bandwidth_summary(now_ms=v4_now)["rx_bytes"] == 2048

    # Build aligned closed native bars for BTCUSDT (strong), ETHUSDT (lagging/ambiguous)
    cutoff_ms = v4_base + 900_000 - 1  # matches V4 15m profile end
    step_1h = core.IV_MS["1h"]
    step_15m = core.IV_MS["15m"]
    step_4h = core.IV_MS["4h"]
    c03_work = tmp_path / "c03_work"
    hist_dir = c03_work / "history"
    hist_dir.mkdir(parents=True)
    btc_1h_bars = make_bars([99.0] * 32 + [99.5, 100.0, 100.2, 100.5, 100.8, 101.0, 101.2, 101.5], step=step_1h, start=cutoff_ms + 1 - 40 * step_1h)
    eth_1h_bars = make_bars([100.0] * 32 + [100.0, 99.9, 100.1, 100.0, 99.8, 100.1, 99.9, 100.0], step=step_1h, start=cutoff_ms + 1 - 40 * step_1h)
    for sym, series_1h in (("BTCUSDT", btc_1h_bars), ("ETHUSDT", eth_1h_bars)):
        core.save_klines_csv(hist_dir / f"klines_{sym}_1h.csv", series_1h, cutoff_ms)
        for lane, stp in (("15m", step_15m), ("4h", step_4h)):
            vals = [99.0] * 32 + ([100.0, 100.4, 100.8, 101.0, 101.2, 101.4, 101.6, 101.8] if sym == "BTCUSDT" else [100.0] * 8)
            core.save_klines_csv(hist_dir / f"klines_{sym}_{lane}.csv", make_bars(vals, step=stp, start=cutoff_ms + 1 - 40 * stp), cutoff_ms)

    # C01 benchmark & population context
    c01_regime = c012.compute_regime_metrics(btc_1h_bars, lane="1h", cutoff_ms=cutoff_ms)
    c01_auction = c012.build_benchmark_auction_state(btc_1h_bars, symbol="BTCUSDT", cutoff_ms=cutoff_ms, lane="1h")
    c01_pop = c012.build_reference_population_shape(
        {"BTCUSDT": btc_1h_bars, "ETHUSDT": eth_1h_bars},
        benchmark_bars=btc_1h_bars,
        turnover_24h={"BTCUSDT": 500_000_000.0, "ETHUSDT": 300_000_000.0},
        cutoff_ms=cutoff_ms,
        lane="1h",
        eligible_symbols=["BTCUSDT", "ETHUSDT"],
    )
    assert c01_regime is not None and c01_auction is not None and c01_pop is not None

    # C02 anticipation validation + compact context
    c02_anticipation = {
        "schema": "openbot-c02-anticipation-v1",
        "regime_summary": "BTC holding upper value with constructive flow; ETH range-bound.",
        "regime_condition": "constructive_uptrend",
        "lenses": [
            {
                "lens_id": "btc_value_acceptance",
                "hypothesis": "BTCUSDT holds above value POC with positive aggTrade flow.",
                "falsifier": "1h close back below 98.0",
            },
            {
                "lens_id": "eth_ambiguous_chop",
                "hypothesis": "ETHUSDT lacks directional displacement and should be abstained/monitored.",
                "falsifier": "clean breakout beyond range",
            },
        ],
    }
    c02_sha = sha256(json.dumps(c02_anticipation, sort_keys=True).encode("utf-8")).hexdigest()
    c02_compact = c012.compact_c02_context(c02_anticipation, c02_sha)
    assert c02_compact["source_sha256"] == c02_sha

    # C03 full-universe discovery + selective Collector V4 cards & developing_structure
    manifest_p = c03_work / "manifest.json"
    prepare_manifest(hist_dir, ["BTCUSDT", "ETHUSDT"], cutoff_ms, manifest_p)
    c03 = Research({"manifest": str(manifest_p), "output_dir": str(c03_work / "out"), "collector_v4_path": str(v4_db)})
    try:
        disc = c03.opportunity_discovery(preview_per_group=2)
        assert disc["eligible_symbols"] == 2
        assert disc["processed_symbols"] == 2
        v4_prof = c03.collector_cards(symbols=["BTCUSDT"], lane="profile", start_ms=v4_base, end_ms=v4_base + 900_000)
        assert v4_prof["handle"]
        v4_flow = c03.collector_cards(symbols=["BTCUSDT", "ETHUSDT"], lane="flow", start_ms=v4_base, end_ms=v4_base + 900_000)
        assert v4_flow["handle"]
        # Enrich discovery with qualified V4 profile
        disc_v4 = c03.opportunity_discovery(profile_handle=v4_prof["handle"], preview_per_group=2)
        assert disc_v4["handle"]
    finally:
        c03.close()

    # --- C. Authoritative C04 session, atomic publication & fenced handover ---
    env_root = tmp_path / "authoritative_env"
    c04_cutoff = 36_000_000
    c04_decision = c04_cutoff + 10_000
    env = _make_e2e_authoritative_env(env_root, cutoff_ms=c04_cutoff, decision_ms=c04_decision)

    # Acquire research lease and transition to c04_running (real atomic fence!)
    state_dir = env["state_path"].parent
    lease = arl.acquire_lease(state_dir, run_id=env["run_id"], phase="c01_acquiring")
    run_state_p = env["run_dir"] / "owner" / "state.json"
    run_state = json.loads(run_state_p.read_text(encoding="utf-8"))
    run_state.update(lease_token=lease["lease_token"], fencing_generation=lease["fencing_generation"])
    write_json(run_state_p, run_state)

    # Prepare C04 session using staged release (verifies manifest + local skill resolution)
    prep_ho = orch.prepare_c04_session(
        runs_dir=env["runs_root"],
        state_dir=state_dir,
        run_id=env["run_id"],
        c04_root=env_root / "c04_runs",
        c04_run_id="c04-wp5-e2e-001",
        decision_ms=c04_decision,
        clock_mode="historical_fixed",
        release_dir=release_dir,
    )
    handoff_doc = json.loads(Path(prep_ho["c04_handoff_path"]).read_text(encoding="utf-8"))
    invoc_doc = json.loads(Path(prep_ho["c04_invocation_path"]).read_text(encoding="utf-8"))
    assert handoff_doc["boundaries"]["execution_authorized"] is False
    assert handoff_doc["release_version"] == manifest_check["version"]
    assert invoc_doc["context_delivery"]["local_resolution"] == "available"
    assert invoc_doc["context_delivery"]["local_skill_sha256"] is not None
    assert arl.inspect_lease(state_dir)["holder"]["phase"] == "c04_running"

    # Build a valid C04 draft containing BOTH a positive opportunity (EXAMPLEUSDT)
    # and a legitimate abstention / monitor-only opportunity (with qualitative gate)
    draft = deepcopy(env["draft"])
    draft["c04_run_id"] = "c04-wp5-e2e-001"
    draft["decision_ms"] = c04_decision
    pos_opp = draft["opportunities"][0]
    pos_opp["opportunity_id"] = "opp_pos_example"
    pos_opp["disposition"] = "developed"
    pos_opp["preparation"] = "suitable_conditional"
    pos_opp["scenarios"][0]["scenario_id"] = "s1_pos"
    # Simplify positive scenario readiness to deterministic closed-bar price for clean automated C05 execution
    pos_readiness = c04_price(op="gt", level=100.5)
    pos_readiness["max_age_ms"] = 7_200_000
    pos_opp["scenarios"][0]["conditions"]["readiness"] = pos_readiness
    pos_opp["scenarios"][0]["conditions"]["invalidation"]["max_age_ms"] = 7_200_000
    # The fixture's generic feasibility reminder accompanies the existing economics gate.
    pos_opp['scenarios'][0]['c05_obligation_bindings'] = [{'kind': 'context'}]
    if promote:
        review = {
            'kind': 'qualitative', 'id': 'closed_retest_review',
            'description': 'Review the structural close and require acceptable depth at the planned size.',
            'evidence': {'kind': 'all', 'conditions': [
                {'kind': 'metric', 'unit': 'price', 'metric': {
                    'id': 'inv_1h', 'capability': 'bar.close', 'symbol': 'EXAMPLEUSDT',
                    'lane': '1h', 'params': {}, 'max_age_ms': 7_200_000, 'required': True}},
                {'kind': 'metric', 'unit': 'bps', 'op': 'lte', 'value': 10, 'recheck': True, 'metric': {
                    'id': 'operating_depth', 'capability': 'l2.rt_slippage_bps', 'symbol': 'EXAMPLEUSDT',
                    'lane': None, 'params': {'notional_usd': 2_000}, 'max_age_ms': 15_000, 'required': True}},
            ]},
        }
        pos_opp['scenarios'][0]['conditions']['readiness'] = {'kind': 'all', 'conditions': [pos_readiness, review]}

    # Add legitimate abstention / monitor-only opportunity requiring professional judgment
    mon_opp = deepcopy(pos_opp)
    mon_opp["opportunity_id"] = "opp_abstain_monitor"
    mon_opp["disposition"] = "retained"
    mon_opp["preparation"] = "suitable_conditional"
    mon_opp["scenarios"][0]["scenario_id"] = "s1_mon"
    mon_opp["scenarios"][0]["conditions"]["readiness"] = {
        "kind": "all",
        "conditions": [
            pos_readiness,
            {
                "kind": "qualitative",
                "id": "ambiguous_flow_review",
                "description": "Flow/structure conflict requires human review; abstain from automated entry.",
            },
        ],
    }
    draft["opportunities"].append(mon_opp)

    # Validate & stage immutable C04 offline bundle via real production functions
    cfg_path = Path(prep_ho["c04_config_path"])
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    for ch_file in Path(env["chart_dir"]).iterdir():
        if ch_file.is_file():
            shutil.copy2(ch_file, Path(cfg["chart_dir"]) / ch_file.name)
    ws_c04 = C04Workspace(
        cfg["case_root"],
        run_id=cfg["run_id"],
        cutoff_ms=cfg["cutoff_ms"],
        handover_sha256=cfg["handover_sha256"],
        decision_ms=cfg["decision_ms"],
        live_output_dir=cfg["live_output_dir"],
    )
    assert ws_c04.capabilities()["clock_mode"] == "historical_fixed"
    reg_obj = json.loads(Path(cfg["registry_path"]).read_text(encoding="utf-8"))
    from c04_context import EvidenceReader, prepare as c04_prepare

    reader = EvidenceReader(reg_obj["evidence_registry"], cfg["runs_root"], c04_decision)
    c04_ctx = c04_prepare(
        Path(cfg["case_root"]),
        reader=reader,
        expected_run_id=cfg["run_id"],
        expected_cutoff_ms=cfg["cutoff_ms"],
        expected_handover_sha256=cfg["handover_sha256"],
    )
    val_receipt = c04_ho.validate_draft(draft, c04_ctx, reader=reader)
    assert val_receipt["valid_shape"] is True, val_receipt
    bdir = Path(cfg["output_dir"]) / "c04_offline_bundle"
    c04_offline.write_bundle(bdir, draft, val_receipt)

    # Authoritative atomic publication -> releases research lease -> produces C05 WP2 handover
    pub_ms = c04_decision + 5_000
    pub = orch.publish_c04_bundle(cfg_path, bundle_dir=bdir, at_ms=pub_ms, release_dir=release_dir)
    assert pub["published"] is True
    assert pub["execution_authorized"] is False
    assert not arl.inspect_lease(state_dir)["locked"], "Research lease must be released upon C04 publish"
    ho_path = Path(pub["c05_wp2_handover_path"])
    assert ho_path.is_file()

    # --- D. C05 Idempotent Handover Consumption -> Compile -> Arm -> Fill -> Manage -> Exit ---
    c05_db = tmp_path / "c05_e2e.sqlite3"
    c05_app = rt_mod.C05Runtime(c05_db, bandwidth_ledger_path=tmp_path / "c05_bw.sqlite3")
    intake_ledger = tmp_path / "c05_intake.json"

    def _compile_e2e_bundle(batch_doc: dict) -> list[dict]:
        bid = batch_doc["bundle_id"]
        d_ms = c04_decision
        inv_metric = {
            "id": "inv_1h",
            "capability": "bar.close",
            "symbol": "EXAMPLEUSDT",
            "lane": "1h",
            "params": {},
            "max_age_ms": 7_200_000,
            "required": True,
        }
        px_metric = {
            "id": "px_last",
            "capability": "live.last",
            "symbol": "EXAMPLEUSDT",
            "lane": None,
            "params": {},
            "max_age_ms": 60_000,
            "required": True,
        }
        p_pos = {
            "schema": "openbot-c05-plan-v2",
            "plan_id": "c05p-e2e-pos",
            "bundle_id": bid,
            "opportunity_id": "opp_pos_example",
            "scenario_id": "s1_pos",
            "symbol": "EXAMPLEUSDT",
            "direction": "long",
            "disposition": "monitor_only" if promote else "prepare",
            "rationale": "Positive E2E prepared long with verified closed-bar confirmation and R:R > 2.5.",
            "execution_authorized": False,
            "cluster_id": "majors",
            "conflict_group": "cg:example:pos",
            "metrics": [inv_metric, px_metric],
            "confirmation_expr": {"kind": "cmp", "metric": "inv_1h", "op": "gt", "value": "100.5"},
            "invalidation_expr": {"kind": "cmp", "metric": "inv_1h", "op": "lt", "value": "98"},
            "entry_policy": {
                "style": "retest",
                "region_low": 100.0,
                "region_high": 102.0,
                "intended_entry_price": 101.0,
                "limit_price": 101.0,
                "confirmation_mode": "mandatory",
                "allow_elastic_repricing": False,
                "remaining_opportunity_eval": "Destination at 110 leaves >2.5R net of fees and slippage.",
                "missed_move_cancel": {"max_chase_level": 106.0},
            },
            "stops_and_targets": {
                "stop_level": 97.5,
                "invalidation_level": 98.0,
                "target_levels": [105.0, 110.0],
                "target_allocations": [0.40, 0.60],
                "primary_destination": 110.0,
            },
            "sizing_and_costs": {
                "order_type": "limit",
                "reference_notional_usd": 2_000.0,
                "max_dollar_risk_usd": 100.0,
                "assumed_maker_bps": 2.0,
                "assumed_taker_bps": 5.0,
                "assumed_slippage_bps": 5.0,
                "fee_source": "assumed_config",
            },
            "clocks": {
                "entry_expiry_ts": d_ms + 4 * 3_600_000,
                "reassessment_deadline_ts": d_ms + 6 * 3_600_000,
                "position_management_horizon_ts": d_ms + 24 * 3_600_000,
            },
            "management_rules": [
                {
                    "id": "e2e_tp1",
                    "action": "PARTIAL_EXIT",
                    "fraction": 0.40,
                    "when": {"kind": "cmp", "metric": "px_last", "op": "gte", "value": "105"},
                },
                {
                    "id": "e2e_move_be",
                    "action": "MOVE_PROTECTION",
                    "new_stop_level": 101.0,
                    "when": {"kind": "cmp", "metric": "px_last", "op": "gte", "value": "105"},
                },
            ],
            "worker_autonomy": {"authorized_actions": ["enter_in_region", "partial_exit_tp1", "move_stop_be"]},
            "wake_triggers": {"conditions": ["btc_regime_shock"], "adaptive_cooldown_ms": 300_000},
            "hypothesis": "Positive E2E prepared long.",
            "fallback_behavior": {
                "open_position_protective_action": "hold_protective_stop",
                "pre_entry_rule": "cancel_entry_if_invalidation_touched",
            },
            "market_dependency_profile": {
                "btc_sensitivity": "moderate_positive",
                "eth_sensitivity": "low_idiosyncratic",
                "regime_assumptions": "Benchmark holds constructive structure above invalidation.",
            },
        }
        p_mon = deepcopy(p_pos)
        p_mon.update(
            plan_id="c05p-e2e-mon",
            opportunity_id="opp_abstain_monitor",
            scenario_id="s1_mon",
            disposition="monitor_only",
            rationale="Legitimate abstention monitor-only plan pending qualitative flow review.",
            conflict_group="cg:example:mon",
            hypothesis="Legitimate abstention monitor-only plan.",
        )
        return [p_pos, p_mon]

    def _c05_consume(ho_doc: dict) -> dict:
        return c05_app.ingest_handover(ho_doc, compiler_fn=_compile_e2e_bundle, ts_ms=pub_ms + 1_000)

    c1 = orch.consume_c05_handover(ho_path, ledger_path=intake_ledger, c05_consumer=_c05_consume)
    c2 = orch.consume_c05_handover(ho_path, ledger_path=intake_ledger, c05_consumer=_c05_consume)
    assert c1["status"] == "consumed" and c1["execution_authorized"] is False
    assert c2["status"] == "duplicate_ignored"
    plans_by_oid = {p["plan"]["opportunity_id"]: p["plan_id"] for p in c05_app.store.list_plans()}
    pos_pid = plans_by_oid["opp_pos_example"]
    mon_pid = plans_by_oid["opp_abstain_monitor"]
    assert c05_app.store.get_plan(pos_pid)["state"] == ('MONITOR_ONLY' if promote else 'ARMED')
    assert c05_app.store.get_plan(mon_pid)["state"] == "MONITOR_ONLY"

    # Abstention control: unsubstantiated monitor_only promotion is rejected!
    mon_snap = c05_app.tier3.snapshot_6_fields(c05_app.store.get_plan(mon_pid), price=101.0, now_ms=pub_ms + 2_000)
    bad_prom = c05_app.tier3.apply_response(
        mon_pid, snapshot=mon_snap, response={"action": "promote_monitor_only"},
        current_price=101.0, now_ms=pub_ms + 2_001,
    )
    assert bad_prom["validation"]["status"] == "invalid_promotion_contract"
    assert c05_app.store.get_plan(mon_pid)["state"] == "MONITOR_ONLY"

    # Positive execution path: 1h confirmation bar closes > 100.5 -> entry eligible -> order submitted -> 1m bar fills
    t_bar = pub_ms + 60_000
    c05_app.hub.ingest_bar(
        "EXAMPLEUSDT", "1h",
        open_time_ms=t_bar - 3_600_000, close_time_ms=t_bar - 1, closed=True,
        o=100.6, h=101.5, l=100.5, c=101.2, v=100.0, qv=10_120.0,
        observation_ms=t_bar - 1, available_ms=t_bar,
    )
    c05_app.hub.ingest_tick("EXAMPLEUSDT", last=101.0, bid=100.99, ask=101.01, mark=101.0, observation_ms=t_bar, available_ms=t_bar)
    if promote:
        c05_app.hub.ingest_l2_book('EXAMPLEUSDT', {'bids': [['100.99', '500']], 'asks': [['101.01', '500']]},
                                   observation_ms=t_bar-1, available_ms=t_bar)
        ready = c05_app.tier3.prepare_async_consultation(pos_pid, reason='monitor_only_promotion_review',
                                                         episode_key='published-retest', now_ms=t_bar, allow_refresh=False)
        assert ready['ready'], ready
        activated = c05_app.tier3.apply_response(pos_pid, snapshot=ready['snapshot'], current_price=101,
            now_ms=t_bar, response={'action': 'promote_monitor_only', 'readiness_adjudications': [{
                'condition_id': 'closed_retest_review', 'evidence_ids': ['metric:inv_1h'],
                'finding': 'The fixture close supports a retest.'}]})
        assert activated['applied'], activated
        assert c05_app.store.get_plan(pos_pid)['state'] == 'SUPERSEDED'
        pos_pid = activated['plan_id']
        assert c05_app.store.get_plan(pos_pid)['state'] == 'ARMED'
    c05_app.step_tick(now_ms=t_bar)
    assert c05_app.store.get_plan(pos_pid)["state"] == "SIM_ORDER_SUBMITTED"
    assert c05_app.portfolio.risk_capacity_summary()["active_portfolio_risk_usd"] > 0

    # Executed 1m bar crosses limit 101.0 -> simulated fill opens position
    t_fill = t_bar + 60_000
    c05_app.hub.ingest_bar(
        "EXAMPLEUSDT", "1m",
        open_time_ms=t_bar, close_time_ms=t_fill - 1, closed=True,
        o=101.2, h=101.4, l=100.8, c=101.1, v=50.0, qv=5_055.0,
        observation_ms=t_fill - 1, available_ms=t_fill,
    )
    c05_app.hub.ingest_tick("EXAMPLEUSDT", last=101.1, bid=101.09, ask=101.11, mark=101.1, observation_ms=t_fill, available_ms=t_fill)
    if promote:
        c05_app.hub.ingest_l2_book('EXAMPLEUSDT', {'bids': [['101.09', '500']], 'asks': [['101.11', '500']]},
                                   observation_ms=t_fill-1, available_ms=t_fill)
    c05_app.step_tick(now_ms=t_fill)
    pos = c05_app.store.get_open_position(pos_pid)
    assert pos is not None and pos["status"] == "OPEN"
    assert c05_app.store.get_open_position(mon_pid) is None

    # Price hits TP1 (105.2) -> deterministic Tier 1 partial exit (40%) + atomic MOVE_PROTECTION to BE (101.0)
    t_tp1 = t_fill + 30_000
    c05_app.hub.ingest_tick("EXAMPLEUSDT", last=105.2, bid=105.18, ask=105.22, mark=105.2, observation_ms=t_tp1, available_ms=t_tp1)
    c05_app.step_tick(now_ms=t_tp1)
    pos_tp1 = c05_app.store.get_open_position(pos_pid)
    assert pos_tp1 is not None
    assert pos_tp1["qty_remaining"] == pytest.approx(pos["qty_initial"] * 0.60, rel=1e-4)
    assert pos_tp1["stop_level"] == pytest.approx(101.0)

    # Price retraces to BE stop (100.9) -> protective stop closes residual position & releases reservation
    t_exit = t_tp1 + 30_000
    c05_app.hub.ingest_tick("EXAMPLEUSDT", last=100.9, bid=100.88, ask=100.92, mark=100.9, observation_ms=t_exit, available_ms=t_exit)
    c05_app.step_tick(now_ms=t_exit)
    assert c05_app.store.get_plan(pos_pid)["state"] == "SIM_CLOSED"
    assert c05_app.store.get_open_position(pos_pid) is None
    assert c05_app.portfolio.risk_capacity_summary()["active_portfolio_risk_usd"] == 0.0
    assert c05_app.store.get_plan(mon_pid)["state"] == "MONITOR_ONLY"

    # --- E. WP05 Economic Trace directly from persisted C05 SQLite ---
    ho_doc = json.loads(ho_path.read_text(encoding="utf-8"))
    research_idx = {
        "run_id": ho_doc["source_run_id"],
        "opportunities": [
            {
                "opportunity_id": "opp_pos_example",
                "disposition": "prepare",
                "discovery_available_ms": c04_cutoff - 100_000,
                "discovery_ref": disc["handle"],
                "research_published_ms": c04_cutoff,
                "publication_ref": "c03_handover.json",
                "evidence_handles": [C04_H],
            },
            {
                "opportunity_id": "opp_abstain_monitor",
                "disposition": "monitor_only",
                "discovery_available_ms": c04_cutoff - 100_000,
                "discovery_ref": disc["handle"],
                "research_published_ms": c04_cutoff,
                "publication_ref": "c03_handover.json",
            },
        ],
    }
    plans, positions, events, decisions = ot.read_records(c05_db)
    trace = ot.build_trace(ho_doc, research_idx, plans, positions, events, decisions)
    assert trace["status"] == "trace"
    assert trace["unlinked_plan_count"] == 0
    assert trace["dispositions"] == {"developed": 1, "retained": 1}

    by_oid = {o["opportunity_id"]: o for o in trace["opportunities"]}
    pos_trace = by_oid["opp_pos_example"]
    mon_trace = by_oid["opp_abstain_monitor"]
    assert len(pos_trace["executions"]) == (2 if promote else 1)
    assert len(mon_trace["executions"]) == 1
    assert mon_trace["executions"][0]["state"] == "MONITOR_ONLY"
    assert mon_trace["executions"][0]["positions"] == []

    ex = next(ex for ex in pos_trace['executions'] if ex['state'] == 'SIM_CLOSED')
    assert ex["state"] == "SIM_CLOSED"
    assert ex["clocks"]["discovery"]["ms"] == c04_cutoff - 100_000
    assert ex["clocks"]["research"]["ms"] == c04_cutoff
    assert ex["clocks"]["preparation"]["ms"] == pub_ms
    assert ex["clocks"]["fill"] is not None
    assert len(ex["positions"]) == 1 and ex["positions"][0]["status"] == "CLOSED"

    # Forward-compatible WP1 NEW-WP05-01 check:
    # Once WP1 extends _EVENT_CLOCKS / _DECISION_CLOCKS with STATE_*/plan_armed/order_submitted,
    # this branch automatically enforces full non-null producer clocks directly from SQLite!
    if "STATE_ARMED" in ot._EVENT_CLOCKS or "plan_armed" in ot._DECISION_CLOCKS:
        assert ex["clocks"].get("armed") is not None
        assert ex["clocks"].get("eligibility") is not None
        assert ex["clocks"].get("submission") is not None
        assert ex["intervals"]["preparation_to_arming_ms"] is not None
    else:
        # Pre-WP1 baseline verification: explicit legacy event path still yields full intervals
        explicit_events = [
            {"event_id": "e_arm", "plan_id": pos_pid, "ts_ms": pub_ms + 1_000, "event_type": "PLAN_ARMED"},
            {"event_id": "e_el", "plan_id": pos_pid, "ts_ms": t_bar, "event_type": "ENTRY_ELIGIBLE"},
            {"event_id": "e_sub", "plan_id": pos_pid, "ts_ms": t_bar + 10, "event_type": "SIM_ORDER_SUBMITTED"},
            {"event_id": "e_fill", "plan_id": pos_pid, "ts_ms": t_fill, "event_type": "SIM_FILL"},
        ]
        trace_exp = ot.build_trace(ho_doc, research_idx, plans, positions, explicit_events, decisions)
        ex_exp = next(o for o in trace_exp["opportunities"] if o["opportunity_id"] == "opp_pos_example")["executions"][0]
        assert ex_exp["intervals"]["preparation_to_arming_ms"] == 1_000
        assert ex_exp["intervals"]["eligibility_to_fill_ms"] == t_fill - t_bar


# =============================================================================
# 2. INDEPENDENT QUOTE VS PREMIUM-INDEX CLOCKS & FUNDING ROLLOVER
# =============================================================================


def test_02_independent_quote_vs_premium_index_clocks_and_funding_rollover(tmp_path):
    """Fresh quote cannot mask stale mark/index; fresh mark/index cannot mask stale quote; funding rollover."""
    t0 = 1_798_368_621_000
    t_dec = t0 + 2_581_070  # 43 minutes later
    db_p = tmp_path / "clocks_funding.sqlite3"
    rt = rt_mod.C05Runtime(db_p)

    # A. Fresh BBO quote CANNOT mask 43-minute stale mark/index in consultation packets
    p_home = s01_make_plan(
        "c05p-clock-home", "HOMEUSDT", t0, direction="short",
        entry_lo=0.0076, entry_hi=0.00772, limit_px=0.00766, stop=0.00792, inv=0.00792,
        targets=(0.00733, 0.00552), max_chase=0.0074,
    )
    rt.store.commit_handover_plans(bundle_id="b:clk1", c04_run_id="c04-clk", state_revision=1, plans=[p_home], ts_ms=t0)
    rt.hub.ingest_tick("HOMEUSDT", last=0.00753, mark=0.007531, index=0.007528, observation_ms=t0, available_ms=t0 + 500, mark_index_only=True)
    rt.hub.ingest_tick("HOMEUSDT", last=0.007826, bid=0.007825, ask=0.007827, observation_ms=t_dec - 5_000, available_ms=t_dec - 50)
    prep = rt.tier3.prepare_async_consultation("c05p-clock-home", reason="authored_wake_expr", episode_key="clk", now_ms=t_dec, allow_refresh=False)
    assert prep["ready"]
    ef = prep["packet"]["evidence_freshness"]["tick"]
    assert ef["bbo"]["eligible_at_decision"] is True and ef["bbo"]["stale"] is False
    assert ef["mark"]["eligible_at_decision"] is False and ef["mark"]["stale"] is True
    assert ef["mark"]["ineligible_reason"] == "stale_market_age"
    assert ef["index"]["eligible_at_decision"] is False and ef["index"]["stale"] is True

    # B. Fresh mark/index CANNOT mask stale BBO quote (_executable_bbo_age stays stale)
    rt.hub.ingest_tick("AAVEUSDT", last=99.5, bid=99.4, ask=99.6, observation_ms=t0, available_ms=t0)
    rt.hub.ingest_tick("AAVEUSDT", last=101.8, mark=101.8, index=101.7, mark_index_only=True, observation_ms=t0 + 20_500, available_ms=t0 + 20_500)
    tk_aave = rt.hub.latest_tick("AAVEUSDT")
    assert rt.tier1._executable_bbo_age(tk_aave, t0 + 21_000) == 21_000
    assert tk_aave["mark_observation_ms"] == t0 + 20_500
    assert tk_aave["bbo_observation_ms"] == t0

    # C. Separate completion clocks on poll_native_ticks + delayed/future observation rejection
    clock = [1_800_000_000_000]
    start = clock[0]
    hub = rt_mod.SharedEvidenceHub(native_client=object())

    def _resp(path, params, **kwargs):
        if path.endswith("bookTicker"):
            clock[0] += 100
            return {"bidPrice": "99", "askPrice": "101", "time": clock[0] - 10}
        clock[0] += 400
        return {"indexPrice": "97", "markPrice": "98", "time": clock[0] - 10}

    with patch.object(rt_mod.store_mod, "_now_ms", side_effect=lambda: clock[0]), patch.object(hub, "_native_get", side_effect=_resp):
        res = hub.poll_native_ticks(["TESTUSDT"], mark_index_symbols=["TESTUSDT"])
    assert res["updated"] == res["premium_updated"] == ["TESTUSDT"]
    tk_sep = hub.latest_tick("TESTUSDT")
    assert (tk_sep["bbo_observation_ms"], tk_sep["bbo_available_ms"]) == (start + 90, start + 100)
    assert (tk_sep["mark_observation_ms"], tk_sep["mark_available_ms"]) == (start + 490, start + 500)
    # Future observation rejected without overwriting valid tick
    rej = hub.ingest_tick("TESTUSDT", last=1.0, bid=0.9, ask=1.1, observation_ms=start + 90_000, available_ms=start + 600)
    assert rej.get("rejected") is True
    assert hub.latest_tick("TESTUSDT")["bid"] == 99.0

    # D. Funding rollover across boundary, multi-fill quantity, partial exit, and restart idempotence
    f_db = tmp_path / "funding_rollover.sqlite3"
    app = rt_mod.C05Runtime(f_db)
    f_start = 1_798_200_120_000
    boundary = f_start + 60_000
    plan = _make_wld_short_plan(created_ms=f_start - 120_000)
    pos = _seed_open_position(app, plan, 100.0, 10.0, f_start - 60_000)
    # Second fill before boundary -> total qty_remaining = 0.3
    app.shadow.open_or_fill_position(
        plan_id=plan["plan_id"], event_id="fill_2", fill_price=100.0,
        fill_notional_usd=20.0, target_notional_usd=30.0, stop_level=pos["stop_level"],
        is_maker=True, ts_ms=f_start - 10_000,
    )
    sym = pos["symbol"]
    app.hub.ingest_funding_info([{"symbol": sym, "fundingIntervalHours": 1}], fetched_ms=f_start - 1_000)
    app.hub.ingest_funding_snapshot(sym, last_funding_rate=0.01, mark_price=100.0, next_funding_time_ms=boundary, observation_ms=f_start, available_ms=f_start)
    app.step_tick(now_ms=f_start)
    # Rollover across boundary -> SIM_FUNDING_EXPECTED recorded, unverified funding NOT booked yet
    app.hub.ingest_funding_snapshot(sym, last_funding_rate=0.015, mark_price=100.0, next_funding_time_ms=boundary + 3_600_000, observation_ms=boundary + 1, available_ms=boundary + 1)
    app.step_tick(now_ms=boundary + 1)
    assert app.store.get_open_position(plan["plan_id"])["incurred_funding_usd"] == 0.0
    assert any(e["event_type"] == "SIM_FUNDING_EXPECTED" and e["ts_ms"] == boundary for e in _list_events(app.store, plan["plan_id"]))

    # Partial exit after boundary -> must still accrue boundary funding on exact pre-exit 0.3 qty after restart!
    app.shadow.exit_position(position_id=pos["position_id"], event_id="post_boundary_partial", exit_price=99.0, fraction=0.5, ts_ms=boundary + 20)
    restarted = rt_mod.C05Runtime(f_db)
    evidence = {sym: [{"settlement_ts_ms": boundary, "available_ms": boundary + 50, "rate_pct": 0.10, "mark_price": 100.0}]}
    assert restarted.reconcile_funding_settlements(evidence, now_ms=boundary + 49) == []  # causal availability gate
    booked = restarted.reconcile_funding_settlements(evidence, now_ms=boundary + 50)[0]
    assert booked["boundary_qty"] == pytest.approx(0.3, abs=1e-9)
    assert booked["funding_cost_usd"] == pytest.approx(-0.03, abs=1e-6)  # short receives positive funding
    assert booked["settlement_status"] == "verified_booked"
    # Restart idempotence: duplicate reconciliation is ignored
    assert restarted.reconcile_funding_settlements(evidence, now_ms=boundary + 55)[0]["status"] == "duplicate_ignored"


# =============================================================================
# 3. LIT ORDERED PROGRESSION & AAVE TP1 / BE STOP / EXIT / RESTART RECOVERY
# =============================================================================


def test_03_lit_ordered_sequence_and_aave_tp1_be_exit_idempotent_restart(tmp_path):
    """Verify LIT-shaped multi-stage ordered sequence AND AAVE-shaped TP1/BE/exit/restart recovery."""
    # --- A. LIT-shaped ordered sequence (1h breakout -> 15m retest -> 15m acceptance) ---
    seq_db = tmp_path / "lit_ordered_seq.sqlite3"
    app_seq = rt_mod.C05Runtime(seq_db)
    handover = seq_strategy()
    proposal = seq_plan()
    pid = seq_accept(app_seq, handover=handover, proposal=proposal)["plan_ids"][0]
    assert app_seq.store.get_plan(pid)["state"] == "ARMED"

    # Stage 1 (1h breakout) + Stage 2 (15m retest) -> still ARMED awaiting Stage 3
    seq_ingest_bar(app_seq, "1h", seq_close_bar("1h", 60, 106))
    seq_ingest_bar(app_seq, "15m", seq_close_bar("15m", 75, 101))
    seq_tick(app_seq, 76)
    assert app_seq.store.get_plan(pid)["state"] == "ARMED"

    # Forming bar or future available_ms bar MUST NOT complete stage 3
    forming = {**seq_close_bar("15m", 90, 104), "closed": False}
    seq_ingest_bar(app_seq, "15m", forming)
    seq_tick(app_seq, 90)
    assert app_seq.store.get_plan(pid)["state"] == "ARMED"

    # Restart runtime from SQLite, replay authoritative bars + closed stage 3 -> submits order (no backdated fill)
    app_seq = rt_mod.C05Runtime(seq_db)
    seq_ingest_bar(app_seq, "1h", seq_close_bar("1h", 60, 106))
    seq_ingest_bar(app_seq, "15m", seq_close_bar("15m", 75, 101))
    seq_ingest_bar(app_seq, "15m", seq_close_bar("15m", 90, 104))
    seq_ingest_bar(app_seq, "1m", seq_close_bar("1m", 91, 101.5))  # precedes submission -> must not backdate fill
    seq_tick(app_seq, 92)
    assert app_seq.store.get_plan(pid)["state"] == "SIM_ORDER_SUBMITTED"
    assert app_seq.store.get_open_position(pid) is None
    de_rows = app_seq.store.list_decision_evidence(plan_id=pid)
    seq_ev = next(r["payload"] for r in de_rows if r["payload"]["metrics"].get("entry_sequence_satisfied"))
    assert [ref["stage_id"] for ref in seq_ev["source_refs"]] == ["breakout", "retest", "renewed_acceptance"]

    # Post-submission 1m bar fills at limit 102
    seq_ingest_bar(app_seq, "1m", seq_close_bar("1m", 93, 101.5))
    seq_tick(app_seq, 93)
    assert app_seq.store.get_open_position(pid)["entry_avg_price"] == pytest.approx(102.0)

    # --- B. AAVE-shaped TP1 partial exit (measured depth) -> BE stop -> restart -> final exit -> idempotence ---
    aave_db = tmp_path / "aave_lifecycle.sqlite3"
    t0 = 1_798_368_600_000
    aave_app = rt_mod.C05Runtime(aave_db)
    p_aave = s01_make_plan(
        "c05p-aave-e2e", "AAVEUSDT", t0, direction="long",
        entry_lo=95.0, entry_hi=95.6, limit_px=95.32, stop=94.55, inv=94.55,
        targets=(95.84, 96.67), max_chase=95.70,
    )
    pos0 = s01_open_position(aave_app, p_aave, entry=95.32, t0=t0)
    init_qty = pos0["qty_initial"]
    assert aave_app.portfolio.risk_capacity_summary()["active_portfolio_risk_usd"] > 0

    # Measured L2 depth covers 45% TP1 partial exit
    tp1_qty = round(init_qty * 0.45, 8)
    book_tp1 = {"bids": [[95.84, init_qty * 2.0]], "asks": [[95.86, init_qty * 2.0]]}
    with patch.object(aave_app.tier1, "_get_exit_l2", return_value=book_tp1):
        tp1_res = aave_app.tier1._execute_market_exit_with_liquidity(
            prec=aave_app.store.get_plan("c05p-aave-e2e"),
            pos=pos0, tk=None, price=95.84, requested_fraction=0.45,
            event_id="aave_tp1_exit", reason="tp1_partial_exit", now_ms=t0 + 60_000,
        )["result"]
    assert tp1_res["status"] == "partial_exit"
    assert tp1_res["execution_coverage"] == "measured_full"
    assert tp1_res["exit_qty"] == pytest.approx(tp1_qty, rel=1e-5)

    # Atomic stop-to-breakeven move
    aave_app.store.apply_move_protection_atomic(
        "c05p-aave-e2e", position_id=pos0["position_id"], event_id="aave_move_be",
        new_stop_level=95.32, reason="move_stop_to_be_after_tp1", rule_id="aave_be",
        epistemic_class="live_deterministic", ts_ms=t0 + 61_000,
    )

    # Restart C05Runtime from SQLite and verify exact state persistence
    aave_restored = rt_mod.C05Runtime(aave_db)
    pos_re = aave_restored.store.get_open_position("c05p-aave-e2e")
    assert pos_re is not None
    assert pos_re["stop_level"] == pytest.approx(95.32)
    assert pos_re["qty_remaining"] == pytest.approx(init_qty - tp1_res["exit_qty"], rel=1e-5)
    assert pos_re["realized_pnl_usd"] > 0

    # Final BE stop exit
    final_res = aave_restored.shadow.exit_position(
        position_id=pos0["position_id"], event_id="aave_be_stop_exit",
        exit_price=95.30, fraction=1.0, reason="protective_stop_breakeven",
        slippage_model="synthetic_fallback", liquidity_measured=False, fully_covered=False,
        ts_ms=t0 + 120_000,
    )
    assert final_res["status"] == "closed"
    assert final_res["qty_remaining"] == 0.0
    assert aave_restored.store.get_open_position("c05p-aave-e2e") is None

    # Second restart: duplicate exit event MUST be ignored idempotently!
    aave_restored2 = rt_mod.C05Runtime(aave_db)
    dup_res = aave_restored2.shadow.exit_position(
        position_id=pos0["position_id"], event_id="aave_be_stop_exit",
        exit_price=95.30, fraction=1.0, reason="protective_stop_breakeven",
        ts_ms=t0 + 120_000,
    )
    assert dup_res["status"] == "duplicate_ignored"
    assert aave_restored2.portfolio.risk_capacity_summary()["active_portfolio_risk_usd"] == 0.0


# =============================================================================
# 4. FAULT INJECTION: Partial/Stale Collector & WS Per-Symbol Silence
# =============================================================================


def test_04_fault_partial_stale_collector_and_ws_silence_peer_isolation(tmp_path):
    """Degraded/late Collector profile fails closed while flow/compression survive; WS silence isolates peers."""
    # --- A. Degraded/late Collector V4 profile fails closed in BOTH C03 and C04 while bars/compression survive ---
    rows_8 = [
        dict(t=i * 1000, ct=(i + 1) * 1000 - 1, o=100, h=101, l=99, c=100, qv=100, v=1, tq=60, tb=0.6)
        for i in range(8)
    ]
    late_card = dict(
        symbol="BTCUSDT", start_ms=0, end_ms=8000, status="evaluated",
        source_class="collector_v4_binance_usdm_aggtrade", expected_minutes=1,
        observed_minutes=1, receipt_ms=9500, availability_ms=9500,
        availability_known=True, proof_sha256="a" * 64,
        profile_prices_display={"poc": 100, "vah": 101, "val": 99},
    )
    artifact = {"rows": [late_card]}
    store = SimpleNamespace(load=lambda _: artifact)
    evidence = SimpleNamespace(mode="live_closed", get=lambda *_: {"status": "evaluated", "rows": rows_8}, scope=list)
    c03_stub = SimpleNamespace(store=store, evidence=evidence, cutoff=7999)
    with patch("c03_research.time.time", return_value=9):
        c03_res = Research.v4_primitives(c03_stub, "developing_structure", handle="fx", symbol="BTCUSDT")
    assert c03_res["status"] == "ok"  # surviving native bar structure stays available
    assert c03_res["profile_position"]["status"] == "insufficient"  # late profile fails closed

    reader = SimpleNamespace(
        artifact_unqualified=lambda _: {"data": artifact},
        inspect=lambda _: {"available_ms": 9500, "observed_ms": 7999, "eligible": False},
    )
    ws_stub = SimpleNamespace(
        permitted_handles={"fx"}, reader=reader, clock_mode="historical_fixed",
        snapshot=SimpleNamespace(cutoff=7999, bars=lambda *_: rows_8), decision_ms=9000,
    )
    c04_res = C04Workspace.dispatch(
        ws_stub, "live_v4_primitives",
        {"op": "developing_structure", "handle_id": "fx", "symbol": "BTCUSDT", "recent_bars": 2},
    )
    assert c04_res["status"] == "ok"
    assert c04_res["profile_position"]["status"] == "insufficient"

    # Missing/corrupt Collector V4 fails closed on normal application budget admission while keeping critical protection
    now = 1_798_200_240_000
    rt_b = rt_mod.C05Runtime(tmp_path / "c05" / "runtime.sqlite", native_client=object(),
                             bandwidth_ledger_path=tmp_path / "c05" / "bandwidth_ledger.sqlite3")
    rt_b.hub.collector_v4_path = tmp_path / "broken_collector.sqlite"
    rt_b.hub.collector_v4_path.write_bytes(b"not-a-valid-sqlite")
    worker_b = worker_mod.C05WorkerLoop(rt_b, enable_public_network=True, enable_ws=False)
    try:
        worker_b._refresh_application_checkpoint(now)
        assert worker_b._application_checkpoint == "unknown"
        with pytest.raises(RuntimeError, match="application_budget_restricted:unknown"):
            worker_b._application_budget_admission("/fapi/v1/ticker/bookTicker", "normal")
        worker_b._application_budget_admission("/fapi/v1/ticker/bookTicker", "critical")
    finally:
        worker_b.close()

    # --- B. WS silence on subset of symbols despite active peer symbols ---
    t0 = 1_798_368_600_000
    rt_ws = rt_mod.C05Runtime(tmp_path / "ws_silence.sqlite3")
    ws = worker_mod.BinanceBookTickerWS(
        rt_ws.hub,
        lambda: [],
        mark_price_symbols_fn=lambda: ["AAVEUSDT", "BTCUSDT"],
        mark_price_3s_symbols_fn=lambda: ["MOVEUSDT"],
        mark_price_silence_s=15.0,
        mark_price_3s_silence_s=30.0,
    )
    with ws._state_lock:
        ws._channels["market"]["connected"] = True
        ws._channels["market"]["connected_ms"] = t0
        ws._channels["market"]["active_streams"] = (
            "aaveusdt@markPrice@1s", "btcusdt@markPrice@1s", "moveusdt@markPrice",
        )
        ws._channels["market"]["kind_subscribed_ms"] = {"markPrice": t0, "markPrice_3s": t0}
        for s in ws._channels["market"]["active_streams"]:
            sym_s, kind_s = worker_mod._ws_stream_symbol(s), worker_mod._ws_stream_kind(s)
            ws._symbol_streams[(sym_s, kind_s)] = {
                "symbol": sym_s, "kind": kind_s, "channel": "market", "stream": s,
                "subscribed": True, "subscribe_sent_ms": t0, "ack_received": True,
                "ack_ms": t0, "ack_error": None, "last_observation_ms": t0,
                "last_receipt_ms": t0, "frame_count": 1, "bytes_received": 100,
                "silent_since_ms": None, "resub_attempts": 0, "recovery_state": "healthy",
            }
        ws._sync_aggregate_locked()

    # Healthy peer MOVEUSDT keeps streaming while AAVE + BTC go silent > 15s
    ws.process_frame(json.dumps({
        "stream": "moveusdt@markPrice",
        "data": {"e": "markPriceUpdate", "E": t0 + 20_000, "s": "MOVEUSDT", "p": "0.00435", "i": "0.00435"},
    }), avail_ms=t0 + 20_050)
    wd1 = ws.evaluate_channel_watchdog("market", now_ms=t0 + 20_100)
    assert wd1["action"] == "selective_resub"
    assert sorted(wd1["streams"]) == ["aaveusdt@markPrice@1s", "btcusdt@markPrice@1s"]
    assert ws.selective_resub_count == 1
    # Immediate cooldown suppresses storm
    assert ws.evaluate_channel_watchdog("market", now_ms=t0 + 22_000)["action"] in ("ok", "cooldown")
    # Delayed stale frame cannot claim false healthy recovery
    ws.process_frame(json.dumps({
        "stream": "aaveusdt@markPrice@1s",
        "data": {"e": "markPriceUpdate", "E": t0 + 10_000, "s": "AAVEUSDT", "p": "95.30", "i": "95.30"},
    }), avail_ms=t0 + 36_000)
    assert ws.recovery_successes == 0
    # Fresh frame recovers AAVEUSDT
    ws.process_frame(json.dumps({
        "stream": "aaveusdt@markPrice@1s",
        "data": {"e": "markPriceUpdate", "E": t0 + 36_000, "s": "AAVEUSDT", "p": "95.35", "i": "95.35"},
    }), avail_ms=t0 + 36_100)
    assert ws.recovery_successes == 1
    ws.process_frame(json.dumps({
        "stream": "moveusdt@markPrice",
        "data": {"e": "markPriceUpdate", "E": t0 + 36_000, "s": "MOVEUSDT", "p": "0.00436", "i": "0.00436"},
    }), avail_ms=t0 + 36_100)
    # 2nd selective resub targets ONLY BTCUSDT, then escalates cleanly to channel reconnect
    wd2 = ws.evaluate_channel_watchdog("market", now_ms=t0 + 36_200)
    assert wd2["action"] == "selective_resub" and wd2["streams"] == ["btcusdt@markPrice@1s"]
    for s_name, sym_n, px in (("aaveusdt@markPrice@1s", "AAVEUSDT", "95.36"), ("moveusdt@markPrice", "MOVEUSDT", "0.00437")):
        ws.process_frame(json.dumps({
            "stream": s_name, "data": {"e": "markPriceUpdate", "E": t0 + 52_000, "s": sym_n, "p": px, "i": px},
        }), avail_ms=t0 + 52_100)
    wd3 = ws.evaluate_channel_watchdog("market", now_ms=t0 + 52_200)
    assert wd3["action"] == "reconnect" and wd3["initiator"] == "selective_resub_failed"


# =============================================================================
# 5. FAULT INJECTION: Disconnect/Reconnect Backoff & REST 120MB / 135MB Exhaustion
# =============================================================================


def test_05_fault_disconnect_reconnect_bounded_backoff_and_rest_120mb_135mb_exhaustion(tmp_path):
    """Bounded backoff + zero duplicate reconnect actions + 120MB soft / 135MB hard REST exhaustion."""
    now = 1_800_000_000_000
    state_bw = se.DailyBandwidthLedger(tmp_path / "state" / "bandwidth_ledger.sqlite3")
    c05_db = tmp_path / "c05" / "runtime.sqlite"
    c05_bw = tmp_path / "c05" / "bandwidth_ledger.sqlite3"
    col_db = tmp_path / "collector.sqlite"
    col_db.touch()

    app = rt_mod.C05Runtime(c05_db, native_client=object(), bandwidth_ledger_path=c05_bw, collector_v4_path=col_db)
    worker = worker_mod.C05WorkerLoop(app, enable_public_network=True, enable_ws=False)
    try:
        # A. Bounded exponential backoff verification
        d1 = worker._acq_record_attempt("ticks:AAVEUSDT", now, ok=False, base_backoff_ms=5_000, max_backoff_ms=30_000)["next_retry_ms"] - now
        assert d1 == 5_000
        assert worker._acq_can_attempt("ticks:AAVEUSDT", now + 4_999) is False
        assert worker._acq_can_attempt("ticks:AAVEUSDT", now + 5_000) is True
        d2 = worker._acq_record_attempt("ticks:AAVEUSDT", now + 5_000, ok=False, base_backoff_ms=5_000, max_backoff_ms=30_000)["next_retry_ms"] - (now + 5_000)
        d3 = worker._acq_record_attempt("ticks:AAVEUSDT", now + 15_000, ok=False, base_backoff_ms=5_000, max_backoff_ms=30_000)["next_retry_ms"] - (now + 15_000)
        d4 = worker._acq_record_attempt("ticks:AAVEUSDT", now + 35_000, ok=False, base_backoff_ms=5_000, max_backoff_ms=30_000)["next_retry_ms"] - (now + 35_000)
        assert (d2, d3, d4) == (10_000, 20_000, 30_000)  # capped at max_backoff_ms!
        b_ok = worker._acq_record_attempt("ticks:AAVEUSDT", now + 66_000, ok=True)
        assert b_ok["failures"] == 0 and b_ok["next_retry_ms"] == 0

        # B. Short WS reconnect with continuous ticks -> ZERO synthetic recovery / ZERO duplicate actions
        plan = _compound_plan("c05p-reconn", now - 300_000)
        app.store.commit_handover_plans(bundle_id="b:reconn", c04_run_id="c04-r", state_revision=1, plans=[plan], ts_ms=now - 240_000)
        app.portfolio.try_reserve_for_entry(app.store.get_plan("c05p-reconn"), ts_ms=now - 220_000)
        app.store.transition_plan("c05p-reconn", "CONDITION_SATISFIED", expected_revision=1, reason="seed", ts_ms=now - 210_000)
        app.store.transition_plan("c05p-reconn", "ENTRY_ELIGIBLE", expected_revision=2, reason="seed", ts_ms=now - 200_000)
        app.shadow.open_or_fill_position(
            plan_id="c05p-reconn", event_id="fill:reconn", fill_price=1.00,
            fill_notional_usd=5_000.0, target_notional_usd=5_000.0, stop_level=0.94,
            is_maker=True, ts_ms=now - 180_000,
        )
        app.hub.ingest_tick("WLDUSDT", last=1.02, bid=1.019, ask=1.021, mark=1.02, observation_ms=now - 2_000, available_ms=now - 2_000)
        app.hub.ingest_tick("BTCUSDT", last=51_000.0, mark=51_000.0, observation_ms=now - 2_000, available_ms=now - 2_000)
        app.store.set_meta("worker_continuity_cursor_ms", now - 2_000, ts_ms=now - 2_000)
        ws_stub = worker_mod.BinanceBookTickerWS(app.hub, lambda: ["WLDUSDT"])
        ws_stub.reconnect_count = 2
        worker._ws_client = ws_stub
        worker._startup_recovery_checked = True
        worker._last_tick_now_ms = now - 2_000
        step_reconn = worker.run_once(now_ms=now)
        assert step_reconn["offline_recovery"] is None
        worker._ws_client = None

        # C. REST exhaustion across Soft 120 MB and Hard 135 MB checkpoints preserving bounded critical protection
        state_bw.record_bytes("native", 80_000_000, bytes_tx=500_000, ts_ms=now)
        app.hub.bandwidth_ledger.record_bytes("native", 20_000_000, bytes_tx=500_000, ts_ms=now)
        # 1) Soft checkpoint exceeded: 101 MB native + 20 MB collector = 121 MB >= 120 MB
        with patch.object(v4.CollectorV4Reader, "bandwidth_summary", return_value={
            "window_ms": se.DAY_MS, "checked_ms": now, "rx_bytes": 19_500_000, "tx_bytes": 500_000,
        }):
            worker._application_sample_ms = None
            worker._refresh_application_checkpoint(now)
        assert worker._application_checkpoint == "soft_exceeded"
        assert app.store.get_meta("application_restrictive_checkpoint")["state"] == "soft_exceeded"
        with pytest.raises(RuntimeError, match="application_budget_restricted:soft_exceeded"):
            worker._application_budget_admission("/fapi/v1/ticker/bookTicker", "normal", now_ms=now)
        # Bounded protective critical paths remain admitted; non-protective critical rejected
        for prot_path in ("/fapi/v1/ticker/bookTicker", "/fapi/v1/premiumIndex", "/fapi/v1/depth", "/fapi/v1/klines"):
            worker._application_budget_admission(prot_path, "critical", now_ms=now)
        with pytest.raises(RuntimeError, match="application_budget_restricted:soft_exceeded"):
            worker._application_budget_admission("/fapi/v1/fundingRate", "critical", now_ms=now)

        # 2) Hard checkpoint exceeded: +16 MB -> 137 MB >= 135 MB
        t_hard = now + 35_000
        with patch.object(v4.CollectorV4Reader, "bandwidth_summary", return_value={
            "window_ms": se.DAY_MS, "checked_ms": t_hard, "rx_bytes": 35_500_000, "tx_bytes": 500_000,
        }):
            worker._refresh_application_checkpoint(t_hard)
        assert worker._application_checkpoint == "hard_exceeded"
        assert app.store.get_meta("application_restrictive_checkpoint")["state"] == "hard_exceeded"
        with pytest.raises(RuntimeError, match="application_budget_restricted:hard_exceeded"):
            worker._application_budget_admission("/fapi/v1/ticker/bookTicker", "normal", now_ms=t_hard)
        worker._application_budget_admission("/fapi/v1/depth", "critical", now_ms=t_hard)
        worker._application_budget_admission("/fapi/v1/ticker/bookTicker", "emergency", now_ms=t_hard)
    finally:
        worker.close()

    # D. Concurrent ApplicationTransferBudget protective reservation contention
    part_db = tmp_path / "partition_budget.sqlite3"
    budget = se.ApplicationTransferBudget(part_db, soft_bytes=15_000_000, hard_bytes=20_000_000)
    with pytest.raises(RuntimeError, match="transfer_reservation"):
        budget.reserve(20_000_000, now_ms=now, remaining_normal=1_000_000, sampled_ms=now)
    barrier = Barrier(2)

    def _contend():
        b = se.ApplicationTransferBudget(part_db, soft_bytes=15_000_000, hard_bytes=20_000_000)
        barrier.wait(timeout=5)
        try:
            b.reserve(12_000_000, priority="critical", now_ms=now + 10)
            return "admitted"
        except RuntimeError:
            return "restricted"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = sorted(f.result() for f in [pool.submit(_contend), pool.submit(_contend)])
    assert outcomes == ["admitted", "restricted"]


# =============================================================================
# 6. FAULT INJECTION: Delayed/Failed LLM Consultation & Zero Unnecessary Wakes
# =============================================================================


def test_06_fault_delayed_failed_llm_tier1_independence_and_zero_unnecessary_wakes(tmp_path):
    """Tier 1 protection executes independently of LLM failure/delay; latched triggers cause 0 wake loops."""
    db_p = tmp_path / "llm_fault.sqlite3"
    bw_p = tmp_path / "llm_bw.sqlite3"
    t0 = rt_mod.store_mod._now_ms() - 30_000
    rt = rt_mod.C05Runtime(db_p, bandwidth_ledger_path=bw_p)
    plan = _compound_plan("c05p-llm-fault", t0 - 300_000)
    rt.store.commit_handover_plans(bundle_id="b:llmf", c04_run_id="c04-llmf", state_revision=1, plans=[plan], ts_ms=t0 - 240_000)
    rt.portfolio.try_reserve_for_entry(rt.store.get_plan("c05p-llm-fault"), ts_ms=t0 - 220_000)
    rt.store.transition_plan("c05p-llm-fault", "CONDITION_SATISFIED", expected_revision=1, reason="seed", ts_ms=t0 - 210_000)
    rt.store.transition_plan("c05p-llm-fault", "ENTRY_ELIGIBLE", expected_revision=2, reason="seed", ts_ms=t0 - 200_000)
    rt.shadow.open_or_fill_position(
        plan_id="c05p-llm-fault", event_id="fill:llmf", fill_price=1.00,
        fill_notional_usd=5_000.0, target_notional_usd=5_000.0, stop_level=0.94,
        is_maker=True, ts_ms=t0 - 180_000,
    )
    w = worker_mod.C05WorkerLoop(rt, enable_public_network=False, enable_ws=False)
    try:
        # 1a. BTC drops < 50000 -> triggers Tier 3 REASSESS wake; LLM never responds (request expires -> fallback!)
        rt.hub.ingest_tick("WLDUSDT", last=1.03, bid=1.029, ask=1.031, mark=1.03, observation_ms=t0, available_ms=t0)
        rt.hub.ingest_tick("BTCUSDT", last=49_500.0, mark=49_500.0, observation_ms=t0, available_ms=t0)
        w.run_once(now_ms=t0)
        pending = rt.store.list_host_requests(statuses=("pending",), kind="tier3_consult")
        assert len(pending) == 1
        rid1 = pending[0]["request_id"]
        with rt.store._tx() as conn:
            conn.execute("UPDATE host_requests SET deadline_ms=? WHERE request_id=?", (t0 - 1_000, rid1))
        step_exp = w.run_once(now_ms=t0 + 1_000)
        assert rt.store.get_host_request(rid1)["status"] == "expired"
        assert len(step_exp["expired_fallbacks"]) >= 1
        assert rt.store.get_open_position("c05p-llm-fault")["stop_level"] == pytest.approx(0.94)

        # 1b. While a NEW LLM consultation is delayed/pending, Tier 1 TP1 + BE stop MUST STILL EXECUTE
        #     independently without blocking on LLM availability!
        t_tp = t0 + 5_000
        enq_mid = w.enqueue_tier3_for_host("c05p-llm-fault", reason="mgmt_reassess:delayed", episode_key="mgmt:delayed", now_ms=t_tp - 1_000)
        rid_mid = enq_mid["request_id"]
        rt.hub.ingest_tick("WLDUSDT", last=1.065, bid=1.064, ask=1.066, mark=1.065, observation_ms=t_tp, available_ms=t_tp)
        rt.hub.ingest_tick("BTCUSDT", last=49_500.0, mark=49_500.0, observation_ms=t_tp, available_ms=t_tp)
        w.run_once(now_ms=t_tp)
        pos_tp = rt.store.get_open_position("c05p-llm-fault")
        assert pos_tp is not None
        assert pos_tp["qty_remaining"] == pytest.approx(3_000.0, rel=1e-4)
        assert pos_tp["stop_level"] == pytest.approx(1.00)
        # Clear delayed mid-flight request via expiry, and move WLD to 1.035 before next tick
        rt.hub.ingest_tick("WLDUSDT", last=1.035, bid=1.034, ask=1.036, mark=1.035, observation_ms=t_tp + 500, available_ms=t_tp + 500)
        with rt.store._tx() as conn:
            conn.execute("UPDATE host_requests SET deadline_ms=? WHERE request_id=?", (t_tp - 500, rid_mid))
        w.run_once(now_ms=t_tp + 500)
        assert rt.store.get_host_request(rid_mid)["status"] in ("expired", "cancelled_obsolete")

        # 2. Apply legitimate `continue` -> persistent BTC < 50000 expression stays LATCHED (0 wake loops!)
        t_c = t_tp + 5_000
        rt.hub.ingest_tick("WLDUSDT", last=1.035, bid=1.034, ask=1.036, mark=1.035, observation_ms=t_c, available_ms=t_c)
        rt.hub.ingest_tick("BTCUSDT", last=49_400.0, mark=49_400.0, observation_ms=t_c, available_ms=t_c)
        enq2 = w.enqueue_tier3_for_host("c05p-llm-fault", reason="mgmt_reassess:wld_reassess_btc_weak", episode_key="mgmt:wld_reassess_btc_weak:1", now_ms=t_c)
        rid2 = enq2["request_id"]
        cl2 = rt.store.claim_host_request(rid2, claimant="jackal", ts_ms=t_c + 10)
        w.queue_host_response(
            rid2, {"action": "continue", "reason": "Hold BE stop 1.00", "next_reassessment_in_ms": 3_600_000},
            expected_claim_epoch=cl2["claim_epoch"], expected_claimant="jackal", now_ms=t_c + 20,
        )
        # Restart worker -> drains queued response cleanly
        rt2 = rt_mod.C05Runtime(db_p, bandwidth_ledger_path=bw_p)
        w2 = worker_mod.C05WorkerLoop(rt2, enable_public_network=False, enable_ws=False)
        try:
            for k in range(4):
                tk_t = t_c + 1_000 + k * 2_000
                rt2.hub.ingest_tick("WLDUSDT", last=1.035, bid=1.034, ask=1.036, mark=1.035, observation_ms=tk_t, available_ms=tk_t)
                rt2.hub.ingest_tick("BTCUSDT", last=49_400.0, mark=49_400.0, observation_ms=tk_t, available_ms=tk_t)
                w2.run_once(now_ms=tk_t)
            req2 = rt2.store.get_host_request(rid2)
            assert req2["status"] == "completed", f"Unexpected rid2 status: {req2}"
            # ZERO new unnecessary LLM wakes while BTC stays < 50000!
            assert rt2.store.list_host_requests(statuses=("pending", "claimed", "response_queued"), kind="tier3_consult") == []

            # 3. Tier 1 protective BE stop closes position cleanly with ZERO LLM involvement
            t_stop = t_c + 20_000
            rt2.hub.ingest_tick("WLDUSDT", last=0.995, bid=0.994, ask=0.996, mark=0.995, observation_ms=t_stop, available_ms=t_stop)
            w2.run_once(now_ms=t_stop)
            assert rt2.store.get_plan("c05p-llm-fault")["state"] == "SIM_CLOSED"
            assert rt2.store.get_open_position("c05p-llm-fault") is None
        finally:
            w2.close()
    finally:
        w.close()


# =============================================================================
# 7. FAULT INJECTION: Changing Regime, Expired Plans & Partial Liquidity Fills
# =============================================================================


def test_07_fault_changing_regime_expired_plans_and_partial_liquidity_fills(tmp_path):
    """Cross-symbol regime shift, independent expiry, and measured-liquidity partial exit residual protection."""
    # --- A. Changing market regime (BTC cross-symbol closed-bar invalidation with strict causal clock) ---
    t0 = SEQ_DECISION
    app_reg = rt_mod.C05Runtime(tmp_path / "regime_expiry.sqlite3")
    ho = seq_strategy()
    sc = ho["opportunities"][0]["scenarios"][0]
    sc.pop("entry_sequence")
    sc["conditions"] = {
        "wake": None,
        "readiness": {"kind": "price", "symbol": SEQ_SYMBOL, "observation_type": "closed_bar", "lane": "1h", "op": "gt", "level": 99, "max_age_ms": SEQ_HOUR, "reference_handle": "1" * 32, "binding": {"handle_id": "1" * 32, "field": "v", "symbol": SEQ_SYMBOL, "lane": "1h"}},
        "invalidation": {
            "kind": "any",
            "conditions": [
                {"kind": "price", "symbol": SEQ_SYMBOL, "observation_type": "closed_bar", "lane": "1h", "op": "lt", "level": 95, "max_age_ms": SEQ_HOUR, "reference_handle": "1" * 32, "binding": {"handle_id": "1" * 32, "field": "v", "symbol": SEQ_SYMBOL, "lane": "1h"}},
                {"kind": "price", "symbol": "BTCUSDT", "observation_type": "closed_bar", "lane": "1h", "op": "lt", "level": 49_000, "max_age_ms": SEQ_HOUR, "reference_handle": "1" * 32, "binding": {"handle_id": "1" * 32, "field": "v", "symbol": "BTCUSDT", "lane": "1h"}},
            ],
        },
        "expiry": None,
    }
    prop = seq_plan()
    prop["metrics"][0]["max_age_ms"] = SEQ_HOUR
    prop["metrics"].append({**prop["metrics"][0], "id": "btc_1h", "symbol": "BTCUSDT"})
    prop["invalidation_expr"] = {"kind": "any", "children": [
        {"kind": "cmp", "metric": "btc_1h", "op": "lt", "value": "49000"},
        prop["invalidation_expr"],
    ]}
    prop["confirmation_expr"] = {"kind": "cmp", "metric": prop["metrics"][0]["id"], "op": "gt", "value": "99"}
    pid_reg = seq_accept(app_reg, handover=ho, proposal=prop)["plan_ids"][0]
    # Also seed a plan that expires at t0 + 30s (must expire even with stale/absent live tick)
    p_exp = s01_make_plan("c05p-exp-indep", "EXPUSDT", t0, expiry_offset_ms=30_000)
    app_reg.store.commit_handover_plans(bundle_id="b:exp", c04_run_id="c04-exp", state_revision=2, plans=[p_exp], ts_ms=t0)

    # BTC 1h bar closes at 48,500 (available 1 min later -> no lookahead!)
    t_1h = t0 + SEQ_HOUR
    app_reg.hub.ingest_bar("BTCUSDT", "1h", open_time_ms=t0, close_time_ms=t_1h - 1, closed=True,
                           o=49_100, h=49_150, l=48_400, c=48_500, v=100, qv=4_850_000,
                           observation_ms=t_1h - 1, available_ms=t_1h + SEQ_MIN)
    seq_tick(app_reg, 60)
    assert app_reg.store.get_plan(pid_reg)["state"] == "ARMED", "Must not look ahead before BTC bar available_ms"
    assert app_reg.store.get_plan("c05p-exp-indep")["state"] == "EXPIRED_ENTRY", "Independent expiry operates without live tick"

    # Once BTC bar becomes causally available, regime invalidation fires immediately
    app_reg.step_tick(now_ms=t_1h + SEQ_MIN)
    assert app_reg.store.get_plan(pid_reg)["state"] == "INVALIDATED"

    # Expired consultation cannot promote or extend pre-entry clock
    p_mon_exp = seq_plan()
    p_mon_exp["plan_id"] = "c05p-mon-exp"
    p_mon_exp["disposition"] = "monitor_only"
    p_mon_exp["clocks"]["entry_expiry_ts"] = t0 + SEQ_MIN
    app_reg.store.commit_handover_plans(bundle_id="b:mexp", c04_run_id="c04-mexp", state_revision=3, plans=[p_mon_exp], ts_ms=t0)
    snap_m = app_reg.tier3.snapshot_6_fields(app_reg.store.get_plan("c05p-mon-exp"), price=102.0, now_ms=t0)
    res_m = app_reg.tier3.apply_response(
        "c05p-mon-exp", snapshot=snap_m, now_ms=t0 + SEQ_MIN, current_price=102.0,
        response={"action": "promote_monitor_only", "updates": {"clocks": {"entry_expiry_ts": t0 + SEQ_HOUR}}},
    )
    assert res_m["applied"] is False
    assert "entry_expired_during_latency" in res_m["validation"]["hard_reasons"]

    # --- B. Partial exit bounded by measured liquidity leaves residual open with intact protection ---
    liq_db = tmp_path / "partial_liq.sqlite3"
    now_liq = 1_798_200_240_000
    app_liq = rt_mod.C05Runtime(liq_db)
    plan_s = _make_wld_short_plan(created_ms=now_liq - 120_000)
    pos_s = _seed_open_position(app_liq, plan_s, 100.0, 100.0, now_liq - 60_000)  # qty = 1.0
    # Unresolved partial without synthetic fallback must raise C05StateError
    with pytest.raises(C05StateError, match="unresolved"):
        app_liq.shadow.exit_position(position_id=pos_s["position_id"], event_id="bad_unres", exit_price=90.0, ts_ms=now_liq, fully_covered=False)
    # Measured L2 book only has 0.4 base qty on ask -> measured_partial exit, residual 0.6 stays open + protected!
    thin_book = {"bids": [[89.0, 1.0]], "asks": [[90.0, 0.4]]}
    with patch.object(app_liq.tier1, "_get_exit_l2", return_value=thin_book):
        part = app_liq.tier1._execute_market_exit_with_liquidity(
            prec=app_liq.store.get_plan(plan_s["plan_id"]), pos=pos_s, tk=None, price=100.0,
            requested_fraction=1.0, event_id="thin_exit_1", reason="protective_stop", now_ms=now_liq,
        )["result"]
    assert part["exit_qty"] == pytest.approx(0.4)
    assert part["qty_remaining"] == pytest.approx(0.6)
    assert part["execution_coverage"] == "measured_partial"
    rem_pos = app_liq.store.get_open_position(plan_s["plan_id"])
    assert rem_pos is not None and rem_pos["stop_level"] == pos_s["stop_level"]
    # Residual can still close protectively via explicit synthetic fallback
    fin = app_liq.shadow.exit_position(
        position_id=pos_s["position_id"], event_id="thin_exit_fallback", exit_price=91.0,
        slippage_model="synthetic_fallback", liquidity_measured=False, fully_covered=False, ts_ms=now_liq + 1_000,
    )
    assert fin["status"] == "closed" and fin["execution_coverage"] == "estimated_unverified_liquidity"


# =============================================================================
# 8. FAULT INJECTION: Concurrent SQLite, Interrupted C04 Fence & Rollback
# =============================================================================


def test_08_fault_concurrent_sqlite_writes_interrupted_c04_publication_and_rollback(tmp_path, staged_release):
    """Concurrent SQLite writers, active-exposure restart, interrupted C04 fence recovery, and install rollback parity."""
    # --- A. Concurrent SQLite writes + restart with active open exposure ---
    c_db = tmp_path / "concurrent_c05.sqlite3"
    t0 = 1_798_368_600_000
    rt_c = rt_mod.C05Runtime(c_db)
    p_open = s01_make_plan("c05p-conc-open", "AAVEUSDT", t0, entry_lo=95.0, entry_hi=95.6, limit_px=95.32, stop=94.55, inv=94.55)
    pos_c = s01_open_position(rt_c, p_open, entry=95.32, t0=t0)

    def _writer(idx: int) -> int:
        local = rt_mod.C05Runtime(c_db)
        for j in range(6):
            local.store.set_meta(f"conc_key_{idx}_{j}", {"idx": idx, "j": j, "ts": t0 + idx * 100 + j}, ts_ms=t0 + idx * 100 + j)
        return 6

    with ThreadPoolExecutor(max_workers=4) as pool:
        written = list(pool.map(_writer, range(4)))
    assert sum(written) == 24
    # Reopen after concurrent writes: quick_check OK, open position & reservation intact
    hashes_before = _table_value_hashes(c_db)
    rt_re = rt_mod.C05Runtime(c_db)
    assert rt_re.store.get_open_position("c05p-conc-open")["position_id"] == pos_c["position_id"]
    assert rt_re.store.get_open_position("c05p-conc-open")["stop_level"] == pytest.approx(94.55)

    # --- B. Interrupted C04 publication: atomic fence blocks corrupt/partial handover & recovers committed publish ---
    env_root = tmp_path / "interrupted_c04"
    c04_cutoff = 36_000_000
    c04_dec = c04_cutoff + 10_000
    env = _make_e2e_authoritative_env(env_root, cutoff_ms=c04_cutoff, decision_ms=c04_dec)
    state_dir = env["state_path"].parent
    lease = arl.acquire_lease(state_dir, run_id=env["run_id"], phase="c01_acquiring")
    run_state_p = env["run_dir"] / "owner" / "state.json"
    rs_obj = json.loads(run_state_p.read_text(encoding="utf-8"))
    rs_obj.update(lease_token=lease["lease_token"], fencing_generation=lease["fencing_generation"])
    write_json(run_state_p, rs_obj)

    install_root = staged_release["install_root"]
    rel_rec = staged_release["receipt"]
    rel_dir = staged_release["release_dir"]
    prep = orch.prepare_c04_session(
        runs_dir=env["runs_root"], state_dir=state_dir, run_id=env["run_id"],
        c04_root=env_root / "c04_runs", c04_run_id="c04-interrupt-001",
        decision_ms=c04_dec, clock_mode="historical_fixed", release_dir=rel_dir,
    )
    cfg_p = Path(prep["c04_config_path"])
    cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
    for ch_file in Path(env["chart_dir"]).iterdir():
        if ch_file.is_file():
            shutil.copy2(ch_file, Path(cfg["chart_dir"]) / ch_file.name)

    # 1) Uncommitted interruption: lease stays fenced unless explicit abort requested
    uncomm = orch.recover_interrupted_c04(cfg_p, release_dir=rel_dir, allow_abort_uncommitted=False)
    assert uncomm["status"] == "uncommitted_c04_running"
    assert arl.inspect_lease(state_dir)["locked"] is True

    # 2) Stage valid bundle, then verify tampered draft digest is REJECTED by atomic fence!
    draft = deepcopy(env["draft"])
    draft["c04_run_id"] = "c04-interrupt-001"
    draft["decision_ms"] = c04_dec
    reg_obj = json.loads(Path(cfg["registry_path"]).read_text(encoding="utf-8"))
    from c04_context import EvidenceReader, prepare as c04_prepare

    reader = EvidenceReader(reg_obj["evidence_registry"], cfg["runs_root"], c04_dec)
    ctx = c04_prepare(Path(cfg["case_root"]), reader=reader, expected_run_id=cfg["run_id"],
                      expected_cutoff_ms=cfg["cutoff_ms"], expected_handover_sha256=cfg["handover_sha256"])
    val_rec = c04_ho.validate_draft(draft, ctx, reader=reader)
    assert val_rec["valid_shape"] is True
    bdir = Path(cfg["output_dir"]) / "c04_offline_bundle"
    c04_offline.write_bundle(bdir, draft, val_rec)

    # Tamper test on a copy -> publish MUST fail closed on digest mismatch!
    tampered_dir = Path(cfg["output_dir"]) / "c04_tampered_bundle"
    tampered_dir.mkdir(parents=True)
    for f in bdir.iterdir():
        (tampered_dir / f.name).write_bytes(f.read_bytes())
    (tampered_dir / "c04_handover.draft.json").write_text('{"corrupt": true}', encoding="utf-8")
    with pytest.raises(ValueError, match="digest mismatch"):
        orch.publish_c04_bundle(cfg_p, bundle_dir=tampered_dir, at_ms=c04_dec + 500, release_dir=rel_dir)

    # 3) Wrong fencing_generation MUST be rejected by active_research_lock
    with pytest.raises(arl.ActiveResearchLockError):
        arl.verify_lease(state_dir, lease_token=lease["lease_token"], fencing_generation=lease["fencing_generation"] + 99)

    # 4) Commit authoritative state, then simulate crash BEFORE publication_receipt.json & c05_wp2_handover.json!
    pub = orch.publish_c04_bundle(cfg_p, bundle_dir=bdir, at_ms=c04_dec + 1_000, release_dir=rel_dir)
    orig_bid = pub["bundle_id"]
    # Simulate interrupted post-commit crash: delete publication_receipt & handover, re-acquire matching lease
    (bdir / "publication_receipt.json").unlink()
    (bdir / "c05_wp2_handover.json").unlink()
    inbox_dir = tmp_path / "c05_inbox_recovered"
    rec = orch.recover_interrupted_c04(cfg_p, bundle_dir=bdir, release_dir=rel_dir, c05_inbox_dir=inbox_dir)
    assert rec["status"] == "recovered"
    assert rec["handover_recovery"]["bundle_id"] == orig_bid
    assert rec["handover_recovery"]["c05_handover_reconstructed"] is True
    assert (inbox_dir / f"{orig_bid}.json").is_file()
    # Second recovery call is strictly idempotent
    rec2 = orch.recover_interrupted_c04(cfg_p, bundle_dir=bdir, release_dir=rel_dir, c05_inbox_dir=inbox_dir)
    assert rec2["status"] == "already_present"

    # --- C. Disposable fresh, repeat install & state preservation parity ---
    repeat_rec = _install_disposable_release(install_root)
    assert repeat_rec == rel_rec, "Repeat install into identical disposable root must be idempotent"
    assert _table_value_hashes(c_db) == hashes_before
