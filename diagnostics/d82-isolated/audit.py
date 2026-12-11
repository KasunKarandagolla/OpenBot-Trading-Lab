"""Read-only reconciliation of D82's original job, diagnostic export and host records."""
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import re
from pathlib import Path
import sqlite3
import sys
import zipfile


def read(path):
    return json.loads(path.read_bytes())


def sha(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def zip_sha(package, name):
    with package.open(name) as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def archive(path, job):
    with zipfile.ZipFile(path) as package:
        assert package.testzip() is None
        root = next(n for n in package.namelist() if n.endswith("/manifest.json")).rsplit("/", 1)[0]
        manifest = json.loads(package.read(root + "/manifest.json"))
        files = manifest["package_files"]
        for row in files:
            name = root + "/" + row["path"]
            assert package.getinfo(name).file_size == row["bytes"]
            assert zip_sha(package, name) == row["sha256"]
        source_files = manifest["source_job_files"]
        for row in source_files:
            source = job / row["path"].removeprefix("evidence/job/")
            assert source.stat().st_size == row["source_bytes"]
            assert sha(source) == row["source_sha256"]
            assert zip_sha(package, root + "/" + row["path"]) == row["export_sha256"]
        # Report filenames only if a supposedly sanitized export retains the old token.
        token = read(job / "state.json").get("request_id")
        assert isinstance(token, str) and len(token) == 32
        sensitive_exports = [row["path"] for row in files if row["bytes"] < 10_000_000
                             and token.encode() in package.read(root + "/" + row["path"])]
        return {"sha256": sha(path), "crc_and_manifest": "VERIFIED",
                "package_files_verified": len(files), "original_files_verified": len(source_files),
                "changed_in_export": [row["path"] for row in source_files
                                      if row["source_sha256"] != row["export_sha256"]],
                "archive_members_with_retained_owner_token": sensitive_exports}


def historical(job, external):
    report = read(job / "report.json")
    index = report["evidence"]
    coverage = report["scope"]
    inventory_checkpoint = read(job / "checkpoints/inventory_and_initial_context.json")
    checkpoint = read(job / "checkpoints/basis_broad_and_causal_batches.json")
    broad = checkpoint["evidence"]
    inventory = broad["inventory"]
    history = [row for row in index.values() if row["kind"] == "HISTORY"]
    symbols = sorted(row["symbol"] for row in index.values() if row["kind"] == "INSTRUMENT")
    assert symbols == sorted(inventory["identity_hashes"]) == sorted(inventory["verified_eligible_subset"])
    assert inventory == inventory_checkpoint["evidence"]["inventory"]
    methods = [row for row in index.values() if row["kind"] == "METHOD"]

    def memberships(groups):
        occurrences = Counter(symbol for group in groups for symbol in group)
        return {"unique_contracts": len(occurrences),
                "timeframe_multiplicity": dict(sorted(Counter(occurrences.values()).items()))}

    nomination_rows = [row for row in index.values() if row["kind"] == "NOMINATION"]
    lanes = {}
    for tf, row in coverage["price_coverage"].items():
        pack = next(p for p in broad["packs"] if p["timeframe"] == tf)
        scoped = [v for v in index.values() if v["timeframe"] == tf]
        nominations = [v for v in nomination_rows if v["timeframe"] == tf]
        lanes[tf] = {**row, "nominations": len(nominations),
                     "nomination_route_multiplicity": dict(Counter(len(v["payload"]["routes"])
                                                                     for v in nominations)),
                     "obligation_leads": coverage["assessment_obligations"][tf]["lead_count"],
                     "sampled_method_status": dict(Counter(v["qualification"] for v in scoped
                                                           if v["kind"] == "METHOD")),
                     "qualified_scalar_fields": dict(Counter(v["payload"].get("measurement", "OLDER_POINT_SHAPE") for v in scoped
                         if v["kind"] == "SCALAR" and v["qualification"] == "QUALIFIED")),
                     "provider_reported_scalar_fields": dict(Counter(v["payload"].get("measurement", "OLDER_POINT_SHAPE") for v in scoped
                         if v["kind"] == "SCALAR" and v["qualification"] == "PROVIDER_REPORTED")),
                     "basis_attempts": len(pack["attempts"]),
                     "basis_fields_absent_from_pack": sorted(set(pack["column_ids"]) -
                         {field for m in pack["measurements"].values() for field in m["values"]})}
    review, = (job / "review").iterdir()
    req = read(review / "request.json")
    ready = read(review / "ready.json")
    assert ready["request_sha256"] == sha(review / "request.json")
    assert ready["evidence_sha256"] == sha(review / "evidence.txt")
    assert req == read(review / "evidence.txt") and req["material_sha256"] == ready["material_sha256"]
    assert req["index"] == {tf: dict(Counter(row["kind"] for row in index.values() if row["timeframe"] == tf))
                           for tf in req["index"]}
    completion = read(job / "completion.json")
    publication = read(job / "publication.json")
    assert sha(job / "report.json") == completion["report_sha256"] == publication["report_sha256"]
    assert sha(job / "report.md") == publication["artifact_sha256"]
    state = read(job / "state.json")
    submission = read(review / "submission.json")
    return {
        "source_files": {path.relative_to(job).as_posix(): {"bytes": path.stat().st_size,
                         "sha256": sha(path)} for path in sorted(job.rglob("*")) if path.is_file()},
        "inventory": {k: inventory[k] for k in ("mode", "content_sha256", "source_id", "source_snapshot_complete",
                                                "inventory_seen", "source_total_rows", "eligible_contracts")},
        "eligible_contracts": symbols, "excluded_contracts": len(inventory["excluded"]),
        "inventory_checkpoints_equal": True, "cutoffs": broad["frozen_cutoffs"],
        "historical_clock": req["as_of"], "lane_coverage": lanes,
        "acquisition_complete": coverage["acquisition_complete"], "source_faults": coverage["source_faults"],
        "coverage_limits": {k: broad["coverage"][k] for k in ("all_market_structurally_covered",
            "full_core_evaluated", "production_remote_method_evaluated", "specialist_evaluated")},
        "nomination_overlap": memberships([[row["symbol"] for row in nomination_rows if row["timeframe"] == tf]
                                            for tf in lanes]),
        "obligation_lead_overlap": memberships([coverage["assessment_obligations"][tf]["lead_symbols"]
                                                 for tf in lanes]),
        "nomination_stages": dict(Counter(row["payload"]["stage"] for row in nomination_rows)),
        "evidence_kinds": dict(Counter(row["kind"] for row in index.values())),
        "candidate_scopes": sorted({(row["symbol"], row["timeframe"]) for row in index.values()
                                     if row["kind"] == "CANDIDATE"}),
        "method_ids": sorted({row["payload"]["method"] for row in methods}),
        "method_statuses": dict(Counter(row["payload"]["status"] for row in methods)),
        "dangling_top_level_dependencies": sum(dep not in index for row in index.values()
                                               for dep in row["depends_on"]),
        "histories": [{"symbol": row["symbol"], "timeframe": row["timeframe"],
                       "start": datetime.fromtimestamp(row["payload"]["window_start_ms"] / 1000,
                                                       timezone.utc).isoformat(),
                       "end": row["payload"]["window_end"], "bars": len(row["depends_on"]),
                       "source_sha256": row["payload"]["source"]["source_response_sha256"]}
                      for row in sorted(history, key=lambda row: (row["timeframe"], row["symbol"]))],
        "point_records": dict(Counter(f'{row["point_route"]}/{row["qualification"]}' for row in index.values()
                                      if row["kind"] == "POINT_OBSERVATION")),
        "external_context": {"sha256": sha(external), "sources": len(read(external)["sources"]),
                             "submitted_status": report["external_context"]["status"]},
        "original_lifecycle": state["lifecycle"], "original_runtime_remaining": state["runtime_remaining_seconds"],
        "original_resources": report["resources"], "submission": submission,
        "original_report_status": report["state"], "original_completion_status": completion["state"],
        "original_publication_status": publication["publication_status"],
        "original_delivery_status": publication["delivery_status"]}


def host(diag, database, log, job):
    raw = [json.loads(s) for s in (diag / "raw/session-events.jsonl").read_text(encoding="utf-8").splitlines()]
    sids = [row["session_id"] for row in raw if row["event"] == "session"]
    uri = database.resolve().as_uri() + "?mode=ro"
    result = []
    with sqlite3.connect(uri, uri=True) as conn:
        conn.row_factory = sqlite3.Row
        for idx, sid in enumerate(sids):
            row = conn.execute("select * from session_v2 where id=?", (sid,)).fetchone()
            turns = list(conn.execute("select * from session_message where session_id=? order by seq", (sid,)))
            tools = []
            for turn in turns:
                for part in conn.execute("select * from session_part where message_id=? order by ordinal",
                                         (turn["id"],)):
                    data = json.loads(part["data"])
                    if data.get("type") != "tool":
                        continue
                    state = data.get("state") or {}
                    name = data.get("name") or data.get("tool") or data.get("rawName") or ""
                    arguments = json.dumps(state.get("input", {}), ensure_ascii=False)
                    paths = {label: label in arguments for label in (
                        "file-start", "file-status", "file-submit", "request.json", "evidence.txt",
                        "basis_broad_and_causal_batches.json")}
                    tools.append({"name": name, "start_ms": (data.get("time") or {}).get("ran"),
                                  "end_ms": (data.get("time") or {}).get("completed"),
                                  "status": state.get("status"),
                                  "paths": [k for k, v in paths.items() if v],
                                  "returned_scanning": "SCANNING" in str(state.get("content", ""))})
            result.append({"archive_session_ordinal": idx, "model": json.loads(row["model"] or "{}"),
                           "idle_outcome": row["idle_outcome"], "idle_ms": row["time_idle"],
                           "input_tokens": row["tokens_input"], "output_tokens": row["tokens_output"],
                           "reasoning_tokens": row["tokens_reasoning"], "tools": tools})
    with log.open(encoding="utf-8", errors="replace") as stream:
        acp = [{"time": re.search(r"\d{4}-\d{2}-\d{2}T[\d:.]+Z", line).group(0), "event": "ACPServerUnavailableError"}
               for line in stream if "ACP ask reply failed" in line and "ACPServerUnavailableError" in line]
    return {"host_database": "OPENED_READ_ONLY", "sessions": result, "acp_log_matches": acp}


def main():
    job, diag, context, database, log, output = map(Path, sys.argv[1:])
    facts = historical(job, context)
    facts["archives"] = {path.name: archive(path, job) for path in sorted(diag.glob("*.zip"))}
    facts["host"] = host(diag, database, log, job)
    output.write_text(json.dumps(facts, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print("Original job, request and publication bindings, archives, and host records reconciled.")


if __name__ == "__main__":
    main()
