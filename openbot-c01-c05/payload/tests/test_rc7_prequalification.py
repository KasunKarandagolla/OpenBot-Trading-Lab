"""Offline cases for the final RC7 pre-qualification corrections."""
import json
from threading import Event, Thread

import pytest

from test_rc7_s2_discovery import _flow, _Reader, rt_mod, worker_mod
import test_v131_c01_c02_upgrade as host_fixtures
import active_research_lock as leases
import c01_c02_context as context
import dynamic_discovery as dynamic
import opportunity_discovery as discovery
import research_session as session


def card(**changes):
    data = dict(symbol="BTCUSDT", status="evaluated", source_class="collector_v4_binance_usdm_aggtrade",
                start_ms=0, end_ms=900_000, observed_minutes=15, expected_minutes=15,
                proof_sha256="1"*64, availability_known=True, availability_ms=900_020,
                receipt_ms=900_020, retrieved_ms=990_000, retrieved_after_cutoff=True,
                first_open_display=100, last_close_display=99, delta_fraction=[24,60])
    return dict(data, **changes)


@pytest.mark.parametrize("mode,receipt,available,cutoff,decision,expected", [
    ("strict_asof", 900_019, 900_020, 900_021, None, True),
    ("strict_asof", 900_021, 900_021, 900_021, None, True),
    ("strict_asof", 900_022, 900_022, 900_021, None, False),
    ("strict_asof", None, 900_020, 900_021, None, False),
    ("strict_asof", 900_010, 900_022, 900_021, None, False),
    ("strict_asof", 900_000, 900_000, 899_998, 900_001, False),
    ("archive_reconstruction", None, None, 899_999, None, True),
    ("live_closed", 900_021, 900_021, 899_999, 989_999, False),
    ("live_closed", 900_021, 900_021, 899_999, 990_000, True),
])
def test_collector_temporal_boundaries(mode, receipt, available, cutoff, decision, expected):
    got = discovery.collector_window_facts(
        card(receipt_ms=receipt, availability_ms=available, availability_known=available is not None),
        mode=mode, observation_cutoff_ms=cutoff, decision_ms=decision,
    )
    assert ("delta_fraction" in got) is expected
    assert got["receipt_ms"] == receipt


def test_strict_excluded_flow_cannot_nominate_or_support_disposition(monkeypatch, tmp_path):
    from test_c03 import bars, core, prepare_manifest, Research

    cutoff = 40 * core.IV_MS["4h"] - 1
    history = tmp_path / "history"
    history.mkdir()
    for lane in discovery.LANES:
        step = core.IV_MS[lane]
        core.save_klines_csv(history / ("klines_BTCUSDT_"+lane+".csv"),
                            bars([100] * 40, step=step, start=cutoff+1-40*step), cutoff)
    manifest = tmp_path / "manifest.json"
    prepare_manifest(history, ["BTCUSDT"], cutoff, manifest, mode="strict_asof", available_ms=cutoff)
    r = Research({"manifest":str(manifest), "output_dir":str(tmp_path/"results")})
    assert r.collector_db is None  # No present-day Collector reads on the strict public path.
    r.collector_db = "injected fixture"
    handle = r.store.put([card(start_ms=cutoff+1-900_000, end_ms=cutoff+1, receipt_ms=cutoff+50,
                               availability_ms=cutoff+50)], r.provenance("collector_market"))["handle"]
    monkeypatch.setattr(r, "collector_market", lambda *args: {"handle":handle})
    result = r.opportunity_discovery()
    assert result["flow_exclusions"] == {"evidence became available after historical decision":1}
    assert result["family_coverage"]["15m"]["flow_price_divergence"]["unavailable"] == 1
    assert not any(x["family"]=="flow_price_divergence" for x in result["family_preview"])
    decision = dict(symbol="BTCUSDT", disposition="develop", reason="flow", alternative="price",
                    evidence_handles=[handle,result["handle"]])
    with pytest.raises(ValueError, match="lacks strict historical evidence"):
        discovery.validate_comparison([decision], symbols={"BTCUSDT"}, load=r.store.load, run_id=r.run_id,
                                      cutoff_ms=cutoff, manifest_sha256=r.evidence.manifest_sha, mode=r.evidence.mode)
    r.close()


def test_inline_brief_numerics_and_provenance_without_mutating_json():
    flow = discovery.collector_window_facts(card(), mode="live_closed", observation_cutoff_ms=899_999,
                                           decision_ms=990_001)
    bundle = dict(cutoff_ms=899_999, benchmark_collector={"BTCUSDT":{"flow":flow, "profile":{
        "status":"unavailable", "reason":"window is incomplete", "evidence_mode":"strict_asof"
    }}})
    before = json.dumps(bundle,sort_keys=True)
    brief = context.render_c01_inline_brief(bundle)["brief_markdown"]
    assert "BTCUSDT V4 flow evaluated (live_closed)" in brief
    assert "window_ms=[0,900000) avail_ms=900020 receipt_ms=900020" in brief
    assert "retrieved_after_cutoff=True" in brief
    assert "profile unavailable (strict_asof)" in brief and "window_ms=[unknown,unknown)" in brief
    assert before == json.dumps(bundle,sort_keys=True)


@pytest.mark.parametrize("mode,conf,expected", [
    ("live_closed", {}, (True,"full_universe_default")),
    ("live_closed", {"comparative_discovery_required":True}, (True,"explicit_enabled")),
    ("live_closed", {"comparative_discovery_required":False}, (True,"missing_bypass_reason")),
    ("live_closed", {"comparative_discovery_required":False,"comparative_discovery_bypass_reason":"owner exception"},
     (False,"owner_exception")),
    ("live_closed", {"sync_scope":"targeted","comparative_discovery_required":True}, (False,"targeted_scope")),
    ("strict_asof", {}, (False,"historical_compatibility")),
])
def test_comparative_policy(mode, conf, expected):
    result = context.comparative_discovery_policy(conf,mode)
    assert (result["required"],result["reason"]) == expected


def test_default_comparative_receipt_is_checked_again_at_publication():
    from test_c03 import Research

    fixture=host_fixtures.HostLifecycle()
    fixture.setUp()
    try:
        cfg_path=fixture.attach()["config"]
        cfg=session.read(cfg_path)
        assert cfg["comparative_discovery_policy"]["required"]
        r=Research(cfg)
        try:
            handles=[r.batch_measure(l,[{"op":"signed_efficiency","args":{"n":8}}])["handle"]
                     for l in context.LANES]
            record=dict(status="completed", method_or_query="native scan", evidence_handles=handles, material_findings=[])
            with pytest.raises(ValueError, match="requires the current opportunity_discovery"):
                r.render_report("Incomplete", independent_discovery=record)
            scan=r.opportunity_discovery()
            record.update(evidence_handles=[scan["handle"]], comparative_decisions=[{
                "symbol":"BTCUSDT","disposition":"defer","reason":"insufficient friction data",
                "alternative":"seek other structure","evidence_handles":[scan["handle"]],
            }])
            r.render_report("Comparative",independent_discovery=record)
        finally:
            r.close()
        cfg["comparative_discovery_required"]=False
        session.write_json(cfg_path,cfg)
        with pytest.raises(ValueError,match="changed comparative discovery policy"):
            session.finish(fixture.s,fixture.start["run_id"])
        cfg["comparative_discovery_required"]=True
        session.write_json(cfg_path,cfg)
        assert session.finish(fixture.s,fixture.start["run_id"])["status"]=="published"
    finally:
        fixture.doCleanups()


def emerging(n):
    return [row for i in range(n)
            for row in _flow([100,100,100,101,108,110+i],symbol=f"COIN{i:03d}USDT")]


def test_admission_full_lease_delayed_receipt_restart_and_expiry(tmp_path):
    rows=emerging(16)
    end=rows[-1]["end_ms"]
    reader=_Reader(rows)
    assert dynamic.poll(tmp_path,reader,now_ms=end+100)["created"]==0
    now=end+100+dynamic.MIN_SCAN_MS
    start=dynamic.poll(tmp_path,reader,now_ms=now)
    assert start["created"]==2 and start["deferred"] >= 14
    first=dynamic.read_queue(tmp_path)
    assert list(first["candidates"].values())[0]["symbol"]=="COIN015USDT"
    for step in range(1,7):
        dynamic.poll(tmp_path,_Reader(rows),now_ms=now+step*dynamic.MIN_SCAN_MS)
    full=dynamic.read_queue(tmp_path)
    assert len(full["candidates"])==12 and full["deferred"]
    clock=now+7*dynamic.MIN_SCAN_MS
    lease=leases.acquire_lease(tmp_path,owner="scheduled",run_id="full",phase="c01_acquiring")
    try:
        assert dynamic.poll(tmp_path,_Reader(rows),now_ms=clock)["status"]=="research_active"
        assert dynamic.read_queue(tmp_path)==full
    finally:
        leases.release_lease(tmp_path,lease_token=lease["lease_token"],fencing_generation=lease["fencing_generation"],
                             run_id="full",reason="fixture")
    cand=next(iter(full["candidates"]))
    dynamic.claim(tmp_path,cand,run_id="focused",now_ms=clock)
    assert dynamic.complete(tmp_path,cand,run_id="focused",status="monitor_only",now_ms=clock)
    assert dynamic.poll(tmp_path,_Reader([]),now_ms=clock)["created"]==1
    after=dynamic.read_queue(tmp_path)
    assert set(full["candidates"]) < set(after["candidates"])
    assert all(v["execution_authorized"] is False for v in after["candidates"].values())
    expired=dynamic.poll(tmp_path,_Reader(rows),now_ms=end+dynamic.MAX_AGE_MS+1)
    assert expired["deferred_expired"]>0 and expired["created"]==0


def test_capacity_stays_bounded_under_515_symbol_pressure(tmp_path):
    rows=emerging(515)
    now=rows[-1]["end_ms"]+1000
    for turn in range(7):
        result=dynamic.poll(tmp_path,_Reader(rows),now_ms=now+turn*dynamic.MIN_SCAN_MS)
        state=dynamic.read_queue(tmp_path)
        assert result["created"]<=2 and len(state["candidates"])<=dynamic.MAX_PENDING
        assert len(state["deferred"])<=dynamic.MAX_DEFERRED
        if turn==0:
            assert result["deferred_evicted_capacity"]>0


def test_new_material_witness_supersedes_deferred_without_duplicate(tmp_path):
    rows=emerging(5)
    now=rows[-1]["end_ms"]+1000
    dynamic.poll(tmp_path,_Reader(rows),now_ms=now)
    leads=dynamic.read_queue(tmp_path)["deferred"]
    old=next(lead for lead in leads if lead["key"]=="closed_breakout:long")
    revised=_flow([100,100,100,120,140,165],symbol=old["symbol"],start=3_600_000+dynamic.STEP_MS)
    status=dynamic.poll(tmp_path,_Reader(revised),now_ms=now+dynamic.STEP_MS)
    assert status["created"]==2
    all_items=list(dynamic.read_queue(tmp_path)["candidates"].values())+dynamic.read_queue(tmp_path)["deferred"]
    same=[i for i in all_items if i["symbol"]==old["symbol"] and (i.get("key")=="closed_breakout:long" or i.get("family")=="closed_breakout")]
    assert len(same)==1 and same[0]["evidence"]["end_ms"]>old["evidence"]["end_ms"]


def test_shutdown_joins_delayed_reader_discards_result_and_can_restart(tmp_path, monkeypatch):
    import collector_v4

    rows=emerging(3)
    clock=rows[-1]["end_ms"]+1000
    started, release = Event(),Event()
    def delayed(*args, **kwargs):
        started.set()
        assert release.wait(5)
        return {"rows":rows}
    runtime=rt_mod.C05Runtime(tmp_path/"worker.sqlite",collector_v4_path=tmp_path/"absent.sqlite")
    worker=worker_mod.C05WorkerLoop(runtime,allow_degraded_no_webhook=True)
    worker.enable_local_discovery(tmp_path)
    monkeypatch.setattr(collector_v4.CollectorV4Reader,"query_flow",delayed)
    worker._schedule_local_discovery(clock)
    try:
        assert started.wait(3)
        closer=Thread(target=worker.close)
        closer.start()
        assert worker._stop_event.wait(3)
        release.set()
        closer.join(5)
        assert not closer.is_alive()
        assert worker._discovery_future.result()["status"]=="cancelled"
        assert not (tmp_path/dynamic.STATE_FILE).exists()
        worker.close()
        assert dynamic.poll(tmp_path,_Reader(rows),now_ms=clock)["created"]==2
    finally:
        release.set()
        worker.close()
