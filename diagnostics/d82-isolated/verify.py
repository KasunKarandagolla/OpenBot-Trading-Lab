"""Exercise the preserved D82 exchange with clearly labelled scripted replies."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import time

from replay import digest, file_hash, read
from researcher.contracts import encode
from researcher.research_loop import REPLY


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("original_job", type=Path)
    parser.add_argument("external_context", type=Path)
    args = parser.parse_args()
    replay = str(Path(__file__).with_name("replay.py"))
    prefix = [sys.executable, "-B", replay]
    command = prefix + ["start", "--original-job", str(args.original_job),
                        "--external-context", str(args.external_context), "--label", "scripted"]
    worker = subprocess.Popen(command, stdout=subprocess.PIPE, text=True)
    start = time.monotonic()
    job = worker.stdout.readline().strip()
    assert job, worker.wait()
    metrics = {"job_id": job, "rounds": [], "recoveries": [], "invalid_submissions": 0}
    unit_path = Path.cwd() / "work/openbot-integration/jobs" / job

    def cli(*values):
        return json.loads(subprocess.check_output(prefix + list(values), text=True))

    def ready(previous=None):
        for _ in range(100):
            status = cli("status", job)
            if status["state"] == "FILE_REVIEW_READY" and status["ai_stage"] != previous:
                return status
            assert worker.poll() is None, status
            time.sleep(0.1)
        raise AssertionError("Next request never published")

    def replace_client(status, phase):
        now = time.monotonic()
        # Stop only this test's observer. The coordinator stays alive.
        command = ("import json,signal,sys; "
                   "from replay import replay_status; "
                   "print(json.dumps(replay_status(sys.argv[1])), flush=True); signal.pause()")
        client = subprocess.Popen([sys.executable, "-B", "-c", command, job],
                                  cwd=Path(replay).parent, stdout=subprocess.PIPE, text=True)
        observed = json.loads(client.stdout.readline())
        assert observed["ai_stage"] == status["ai_stage"]
        client.terminate()
        client.wait(timeout=5)
        again = cli("status", job)
        for field in ("job_id", "ai_stage", "deadline_monotonic", "accept_until_monotonic",
                      "last_successful_checkpoint"):
            assert again.get(field) == status.get(field), field
        assert again["runtime"]["remaining_seconds"] < status["runtime"]["remaining_seconds"]
        metrics["recoveries"].append({"phase": phase, "seconds": time.monotonic() - now,
                                      "stage": status["ai_stage"], "deadline_unchanged": True})

    def packet(status):
        path = Path(status["evidence_path"])
        request = read(path)
        marker = read(path.with_name("ready.json"))
        assert file_hash(path) == marker["evidence_sha256"]
        assert file_hash(path.with_name("request.json")) == marker["request_sha256"]
        assert request == read(path.with_name("request.json"))
        body = {key: value for key, value in request.items() if key != "material_sha256"}
        assert digest(encode(body, compact=True).encode()) == request["material_sha256"]
        assert request["run_id"] == job and request["trade_authorization"] is False
        return request

    def send(status, *, invalid=False, **actions):
        request = packet(status)
        reply = {key: request[key] for key in ("run_id", "revision", "request_id", "material_sha256")}
        reply.update(schema_version=REPLY, trade_authorization=False, **actions)
        if invalid:
            reply["material_sha256"] = "0" * 64
        path = Path(status["draft_path"])
        temporary = path.with_suffix(".tmp")
        temporary.write_text(encode(reply, compact=True) + "\n", encoding="utf-8")
        temporary.replace(path)
        if invalid:
            process = subprocess.run(prefix + ["submit", job, status["ai_stage"]],
                                     text=True, capture_output=True)
            assert process.returncode and "RESEARCH_REPLY_BINDING" in process.stderr
            assert read(path.with_name("submission.json"))["state"] == "REJECTED"
            metrics["invalid_submissions"] += 1
            return
        result = cli("submit", job, status["ai_stage"])
        assert result["status"] == "ACCEPTED" and file_hash(path) == result["sha256"], result
        metrics["rounds"].append({"stage": status["ai_stage"],
                                  "packet_bytes": Path(status["evidence_path"]).stat().st_size,
                                  "draft_bytes": path.stat().st_size,
                                  "actions": list(actions)})

    try:
        first = ready()
        rq = packet(first)
        replace_client(first, "before_first_submission")
        obligations = rq["coverage"]["assessment_obligations"]
        original = read(args.original_job / "report.json")
        evidence = original["evidence"]
        ids_by_scope = {}
        for scope, row in original["scope"]["assessment_obligations"].items():
            ids = [row["id"], *(witnesses[0] for witnesses in row.get("branches", {}).values()
                                 if witnesses)]
            if row.get("lead_count"):
                history = next(v for v in evidence.values() if v["kind"] == "HISTORY"
                               and v["timeframe"] == scope and v["symbol"] in row["lead_symbols"])
                ids.append(history["id"])
            ids_by_scope[scope] = list(dict.fromkeys(ids))
        witnesses = list(dict.fromkeys(key for ids in ids_by_scope.values() for key in ids))
        history = next(v for v in evidence.values() if v["kind"] == "HISTORY"
                       and v["timeframe"] == "15m" and v["symbol"] == "BTCUSDT")
        window = history["payload"]
        before = datetime.fromtimestamp(window["window_start_ms"] / 1000, timezone.utc).isoformat()
        question = {"id": "retained-history", "symbol": "BTCUSDT", "timeframe": "15m",
                    "operation": "CLOSED_HISTORY", "start": before, "end": window["window_end"],
                    "question": "Can the preserved window be retrieved?",
                    "changes": ["Continue the check", "Record the gap"], "essential": False}
        unavailable = {**question, "id": "unavailable-history", "symbol": "AAVEUSDT", "essential": True}
        calculation = {**question, "id": "retained-range", "operation": "HISTORICAL_RANGE"}
        query = {"kind": "BROAD_SCOPE", "timeframe": "15m", "page_bytes": 8000}
        send(first, invalid=True, inspect=[query])
        send(first, inspect=[query, {"ids": witnesses, "page_bytes": 500000}],
             investigate=[question, calculation, unavailable])
        second = ready(first["ai_stage"])
        assert second["last_successful_checkpoint"]["stage"] == first["ai_stage"]
        before_hash = file_hash(unit_path / "review" / first["ai_stage"].lower() / "accepted.json")
        replace_client(second, "after_accepted_submission")
        assert file_hash(unit_path / "review" / first["ai_stage"].lower() / "accepted.json") == before_hash
        response = packet(second)["feedback"]
        first_page, witness_page = [row["inspection"] for row in response if "inspection" in row]
        assert first_page["after"] and first_page["remaining"] and not first_page["detail_omitted"]
        assert {row["id"] for row in witness_page["items"] if "payload" in row} >= set(witnesses)
        answers = {row["question"]["question_id"]: row["question"]
                   for row in response if "question" in row}
        assert answers["retained-history"]["evidence_ids"] == [history["id"]]
        assert answers["retained-range"]["status"] == "ANSWERED"
        assert answers["unavailable-history"]["reason"] == "HISTORICAL_EVIDENCE_UNAVAILABLE"
        support = next(row["id"] for row in witness_page["items"] if row["qualification"] == "QUALIFIED")
        finding = {"id": "scripted-check", "symbol": "BTCUSDT", "timeframe": "15m",
                   "status": "UNKNOWN", "direction": "UNKNOWN", "priority": 1,
                   "maturity": "UNKNOWN", "method": None, "structure": "Scripted history citation.",
                   "trigger": "Unknown.", "invalidation": "Unknown.", "rival": "Unassessed.",
                   "uncertainty": "Technical test only.", "support": [history["id"]],
                   "historical": [history["id"]], "contradiction": [], "facts": [],
                   "scenario": None, "room_evidence_id": None}
        send(second, inspect=[{**query, "after": first_page["after"]}],
             assessments=[{"scope": scope, "evidence_ids": refs,
                           "interpretation": "Scripted evidence witness admission check."}
                          for scope, refs in ids_by_scope.items()],
             findings=[finding],
             context=[{"text": "Scripted market context citation check.",
                       "evidence_ids": [support], "historical": [support]}],
             external_context={"status": "PARTIAL", "reuse": list(rq["external_context"]["items"]),
                               "sections": {"synthesis": "Scripted context admission check."},
                               "executive": "Scripted context admission check.",
                               "limitation": "Historical and incomplete."})
        third = ready(second["ai_stage"])
        rq3 = packet(third)
        second_page = rq3["feedback"][0]["inspection"]
        assert not {r["id"] for r in first_page["items"]} & {r["id"] for r in second_page["items"]}
        assert set(rq3["accepted_assessments"]) == set(obligations)
        assert rq3["external_context"]["last_submission"] == "ACCEPTED"
        assert rq3["findings"]["scripted-check"]["status"] == "UNKNOWN"
        metrics["pages"] = [{"records": len(page["items"]),
                             "bytes": len(encode(page, compact=True).encode())}
                            for page in (first_page, witness_page, second_page)]
        send(third, finalize=True)
        assert worker.wait(timeout=90) == 0
        terminal = cli("status", job)
        assert terminal["state"] == "PARTIAL"
        assert terminal["isolated_publication_status"] == "LOCALLY_VERIFIED"
        result = read(unit_path / "report.json")
        assert result["state"] == "INCOMPLETE" and result["rejections"] == []
        assert result["completion_gaps"] == ["UNRESOLVED_QUESTION:unavailable-history"]
        assert all(result["evidence"][key] == row for key, row in evidence.items())
        metrics.update({"terminal": terminal, "records_preserved": len(evidence),
                        "report_bytes": (unit_path / "report.json").stat().st_size,
                        "timing": read(unit_path / "replay-timing.json"),
                        "external_context_records": len(result["external_context"]["evidence_ids"]),
                        "assessments": len(result["assessments"]), "findings": len(result["findings"]),
                        "investigations": len(result["questions"]),
                        "driver_seconds": time.monotonic() - start})
        print(json.dumps(metrics, indent=2))
    finally:
        if worker.poll() is None:
            worker.terminate()
            worker.wait(timeout=10)


if __name__ == "__main__":
    main()
