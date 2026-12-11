"""D82 historical file-exchange qualification. Run from the isolated baseline checkout."""
import argparse
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import socket
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from researcher import external_context, file_transport as transport, openbot_runner as runner
from researcher.agent_review import parse_reply
from researcher.contracts import ContractError, digest, encode, utc
from researcher.numerics import Bar, anchored_value
from researcher.measurements import persistent_residual
from researcher.research_evidence import ResearchEvidence, WIDTHS
from researcher.research_loop import EvidenceIndex, PACKET_BYTES, require
from researcher.research_loop import run_research
from researcher.research_publication import render, seal

BASELINE = "f07e188fad8942b4147741f557a267f0e10bf9d0"
ORIGINAL = "20261211T134109Z-7f39f4d36a5e45f6ba14142b39b30a44"
ORIGINAL_REPORT = "c1fab9e1de189dafde6493548f3681c6f00a747d080f15a3f3440c3eff70de4a"
ORIGINAL_REQUEST = "a5f0ea85035a4fd0d1899ca55bf49648dea5b367f6d44dcf13db349a5b496c8b"
EXTERNAL_CONTEXT = "146bad2d3cde594ad692afcac880f622b2a9b51ec8f2ecc4ae9e53261b80bbd6"
MARKER = "DIAGNOSTIC_REPLAY_ONLY"


def read(path):
    return json.loads(path.read_bytes())


def file_hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


class RetainedEvidence(ResearchEvidence):
    """Reuse the production investigation contract with only retained evidence routes."""

    def __init__(self, index, members, quarantined, historical_time):
        self.index = index
        self.members = members
        self.quarantined = quarantined
        self.clock = lambda: historical_time
        self.answers = {}
        self.histories_by_scope = {}
        self.methods_by_scope = defaultdict(list)
        for row in index.items.values():
            scope = (row["symbol"], row["timeframe"])
            if row["kind"] == "HISTORY":
                self.histories_by_scope[scope] = row
            elif row["kind"] == "METHOD":
                self.methods_by_scope[scope].append(row)

    def _point(self, symbol, timeframe, method, remaining, **kwargs):
        # The retained point rows do not qualify as specialist answers.
        raise ContractError("HISTORICAL_EVIDENCE_UNAVAILABLE")

    def retained_bars(self, symbol, timeframe, start, end):
        history = self.histories_by_scope.get((symbol, timeframe))
        require(history and history["qualification"] == "QUALIFIED",
                "HISTORICAL_EVIDENCE_UNAVAILABLE")
        start_ms = int(utc(start).timestamp()) * 1000
        end_ms = int(utc(end).timestamp()) * 1000
        stamp = lambda row: row["payload"]["open_ms"]
        bars = sorted((self.index.items[key] for key in history["depends_on"]), key=stamp)
        bars = [row for row in bars if start_ms <= stamp(row) < end_ms]
        require([stamp(row) for row in bars] == list(range(start_ms, end_ms, WIDTHS[timeframe] * 1000))
                and all(row["qualification"] == "QUALIFIED"
                        and row["kind"] == "HISTORICAL_BAR"
                        and (row["symbol"], row["timeframe"]) == (symbol, timeframe)
                        and utc(row["payload"]["end"]).timestamp() * 1000
                            == stamp(row) + WIDTHS[timeframe] * 1000 for row in bars),
                "HISTORICAL_EVIDENCE_UNAVAILABLE")
        exact = (start_ms == history["payload"]["window_start_ms"]
                 and utc(end) == utc(history["payload"]["window_end"]))
        return history, bars, exact

    @staticmethod
    def bar_objects(rows):
        decimals = ("open", "high", "low", "close", "base_volume",
                    "quote_volume", "buy_base", "buy_quote")
        bars = []
        for row in rows:
            payload = dict(row["payload"])
            del payload["end"]
            for field in decimals:
                payload[field] = Decimal(payload[field])
            bars.append(Bar(**payload))
        return bars

    def _answer(self, symbol, timeframe, start, end, operation, method, remaining):
        require(remaining() > 0, "RESEARCH_SOURCE_TIME_BUDGET")
        history, bars, exact = self.retained_bars(symbol, timeframe, start, end)
        if operation == "CLOSED_HISTORY":
            return [history["id"]] if exact else [row["id"] for row in bars]
        if operation == "METHODS" and exact:
            methods = [row for row in self.methods_by_scope[(symbol, timeframe)]
                       if row["cutoff"] == history["cutoff"] and
                       (method is None or row["payload"]["method"] == method)]
            require(methods and (method is None or any(
                row["payload"]["status"] in ("COMPUTED", "NO_EVENT_IN_COMPLETE_WINDOW")
                for row in methods)), "HISTORICAL_EVIDENCE_UNAVAILABLE")
            return [history["id"], *(row["id"] for row in methods)]
        calculations = ("HISTORICAL_RANGE", "BAR_FLOW", "ANCHORED_VALUE", "RELATIVE_STRENGTH")
        require(operation in calculations, "HISTORICAL_EVIDENCE_UNAVAILABLE")
        numbers = {}
        payload = {"calculation": operation, "start": start, "end": end,
                   "provenance": "OFFLINE_RECALCULATION_FROM_RETAINED_BARS"}
        inputs = self.bar_objects(bars)
        if operation == "HISTORICAL_RANGE":
            payload["calculation"] = "MAX_HIGH_MINUS_MIN_LOW"
            value = max(bar.high for bar in inputs) - min(bar.low for bar in inputs)
            numbers["range"] = {"value": str(value), "units": "USDT_PER_BASE"}
        elif operation == "BAR_FLOW":
            payload["classification"] = "CLOSED_BAR_REPORTED_TAKER_AGGRESSOR_AGGREGATES"
            for side, units in (("base", "BASE"), ("quote", "USDT")):
                value = sum(2 * getattr(bar, "buy_" + side) - getattr(bar, side + "_volume")
                            for bar in inputs)
                numbers["aggressor_delta_" + side] = {"value": str(value), "units": units}
        elif operation == "ANCHORED_VALUE":
            value = anchored_value(inputs, anchor_ms=inputs[0].open_ms,
                                   anchor_known_at=start)["vwap_whole_bars"]
            require(value is not None, "HISTORICAL_EVIDENCE_UNAVAILABLE")
            numbers["anchored_vwap"] = {"value": str(value), "units": "USDT_PER_BASE"}
        else:
            benchmark = "ETHUSDT" if symbol == "BTCUSDT" else "BTCUSDT"
            _, comparison, _ = self.retained_bars(benchmark, timeframe, start, end)
            payload["result"] = {"benchmark": benchmark,
                                 "relative": persistent_residual(inputs, self.bar_objects(comparison))}
            bars += comparison
        return [self.index.add(
            "HISTORY_CALCULATION", symbol, timeframe, end, payload, numbers=numbers,
            qualification="QUALIFIED", dependencies=[row["id"] for row in bars],
            available_at=max(row["available_at"] for row in bars))]


    def refresh(self, scope, index, *, remaining):
        return {"status": "UNANSWERED", "reason": "HISTORICAL_EVIDENCE_UNAVAILABLE",
                "scope": "NO_LATER_FROZEN_OBSERVATIONS"}


def recorded_folder(job_id):
    folder = runner._job(job_id)
    require((folder / "replay.json").is_file() and
            read(folder / "replay.json")["mode"] == MARKER, "REPLAY_JOB_REQUIRED")
    return folder


def replay_status(job_id):
    folder = recorded_folder(job_id)
    result = runner.file_status(job_id)
    result["mode"] = MARKER
    if "submit_command" in result:
        result.pop("submit_command")
        result["submit_arguments"] = ["submit", job_id, result["ai_stage"]]
    if result["state"] in ("PARTIAL", "COMPLETED"):
        marker = read(folder / "publication.json")
        report = folder / "report.json"
        markdown = folder / "report.md"
        require(file_hash(report) == marker["report_sha256"]
                and file_hash(markdown) == marker["artifact_sha256"],
                "REPLAY_PUBLICATION_INTEGRITY")
        result["isolated_publication_status"] = "LOCALLY_VERIFIED"
        result["historical_markdown"] = str(markdown)
        result["historical_markdown_windows"] = runner._wsl_windows_path(markdown)
        result["historical_evidence_document"] = str(report)
    return result


def start(args):
    require(sys.platform == "linux", "REPLAY_REQUIRES_WSL")
    current_namespace = os.readlink("/proc/self/ns/net")
    parent_namespace = os.environ.get("D82_ORIGINAL_NETNS")
    if parent_namespace is None:
        os.execvp("unshare", ["unshare", "-Urn", "env",
                  f"D82_ORIGINAL_NETNS={current_namespace}",
                  sys.executable, "-B", *sys.argv])
    require(socket.if_nameindex() == [(1, "lo")]
            and current_namespace != parent_namespace,
            "REPLAY_REQUIRES_PRIVATE_NETWORK_NAMESPACE")
    prepared = time.monotonic()
    source = args.original_job.resolve()
    require(source.name == ORIGINAL and file_hash(source / "report.json") == ORIGINAL_REPORT,
            "ORIGINAL_REPORT_IDENTITY_OR_HASH")
    original = read(source / "report.json")
    request_path, = (source / "review").glob("*/request.json")
    require(file_hash(request_path) == ORIGINAL_REQUEST, "ORIGINAL_REQUEST_HASH")
    require(file_hash(args.external_context) == EXTERNAL_CONTEXT, "ORIGINAL_CONTEXT_HASH")
    historical_request = read(request_path)
    historical_time = historical_request["as_of"]
    index = EvidenceIndex()
    index.items = original["evidence"]
    members = {row["symbol"] for row in index.items.values() if row["kind"] == "INSTRUMENT"}
    coverage = original["scope"]
    require(len(members) == coverage["eligible_contracts"] and
            all(key == row["id"] for key, row in index.items.items()),
            "REPLAY_EVIDENCE_IDENTITY")
    adapter = RetainedEvidence(index, members, set(coverage["identity_quarantine"]), historical_time)
    # Preserve the original optional context as an input. The original researcher never submitted it.
    context_source = read(args.external_context)
    _, context_rows = external_context.accept(context_source, {}, historical_time, "retained-origin")
    started = time.monotonic()
    job_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex
    require(job_id != ORIGINAL, "REPLAY_JOB_REQUIRED")
    folder = runner._job(job_id)
    folder.mkdir(parents=True, exist_ok=False)
    runtime = {"started_monotonic": started, "monotonic_boot_id": transport.BOOT_ID,
               "absolute_runtime_seconds": args.seconds}
    runner._write(folder / "replay.json", {
        "mode": MARKER, "original_job": ORIGINAL, "original_report_sha256": ORIGINAL_REPORT,
        "original_request_material_sha256": historical_request["material_sha256"],
        "external_context_sha256": file_hash(args.external_context),
        "historical_time": historical_time, "operator_label": args.label,
        "model_authorship": "UNVERIFIED", "preparation_seconds": started - prepared,
        "network_interfaces": socket.if_nameindex(), "trade_authorization": False})
    runner._write(folder / "state.json", {
        "job_id": job_id, "state": "SCANNING", "stage": "loading_retained_research",
        "supervisor_required": True, "research_contract": "D82_INTERACTION_V1",
        "review_transport": runner.FILE_TRANSPORT, "trade_authorization": False,
        "runtime": runtime, "commit": BASELINE})
    runner._write(folder / "process.json", runner._process_record(os.getpid()))
    runner._write(folder / "worker-process.json", runner._process_record(os.getpid()))
    print(job_id, flush=True)

    def remaining():
        return args.seconds - (time.monotonic() - started)

    def exchange(request, available):
        stage = request["stage"]
        evidence = encode(request, compact=True)
        transport.publish(folder / "review", request, evidence, int(available))
        runner._transition(folder, "FILE_REVIEW_READY", ai_stage=stage)
        raw = transport.wait(folder / "review", stage, int(available),
                             request=request, evidence=evidence)
        accepted = folder / "review" / stage.lower() / "accepted.json"
        runner._transition(folder, "FILE_REVIEW_ACCEPTED", ai_stage=stage,
                           last_successful_checkpoint={
                               "stage": stage, "accepted_file_sha256": file_hash(accepted)})
        return parse_reply(raw, max_bytes=PACKET_BYTES), digest(raw.encode())

    def checkpoint(item):
        stage = item["requests"][-1]["id"]
        target = folder / "checkpoints" / (stage + ".json")
        runner._write(target, item, compact=True)
        runner._transition(folder, None, last_durable_evidence_checkpoint={
            "stage": "research_interaction", "request_id": stage, "sha256": file_hash(target)})

    report = run_research(run_id=job_id, index=index, members=members, coverage=coverage,
                          context=original["market_context_evidence_ids"], clock=adapter.clock,
                          remaining=remaining, exchange=exchange, investigate=adapter.investigate,
                          refresh=adapter.refresh, checkpoint=checkpoint,
                          rolling_context=("REPLAY_RETAINED_UNSUBMITTED", context_rows))
    render_start = time.monotonic()
    document = seal({**report, "job_id": job_id, "mode": MARKER,
                     "research_duration_seconds": render_start - started})
    cutoffs = ", ".join(f"{tf} {row['cutoff']}" for tf, row in coverage["price_coverage"].items())
    label = "Scripted transport check. " if args.label == "scripted" else "OpenBot host test. "
    notice = (f"> {label}Historical evidence of 11 December 2026. "
              f"Frozen cutoffs: {cutoffs}. Historical research clock: {historical_time}. "
              "Retained sources only. No present-day validity or trading authorization.\n\n")
    markdown = notice.encode() + render(document)
    runner._write(folder / "report.json", {**document, "delivery_artifact": {
        "sha256": digest(markdown), "revision": document["revision"]}}, compact=True)
    transport._publish(folder / "report.md", markdown)
    final_state = "COMPLETED" if document["state"] in ("COMPLETE", "COMPLETE_EMPTY") else "PARTIAL"
    runner._write_completion_checkpoint(folder, job_id, BASELINE, final_state, publication_receipt=True)
    runner._transition(folder, final_state, stage="rendering_and_publication",
                       report_path=str(folder / "report.json"))
    runner._write(folder / "replay-timing.json", {
        "preparation_seconds": started - prepared, "research_exchange_seconds": render_start - started,
        "publication_seconds": time.monotonic() - render_start,
        "total_seconds": time.monotonic() - prepared})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    launch = commands.add_parser("start")
    launch.add_argument("--original-job", type=Path, required=True)
    launch.add_argument("--external-context", type=Path, required=True)
    launch.add_argument("--seconds", type=int, choices=range(181, 2101), metavar="181..2100", default=2100)
    launch.add_argument("--label", choices=("scripted", "host-test"), required=True)
    for action in ("status", "submit"):
        sub = commands.add_parser(action)
        sub.add_argument("job_id")
        if action == "submit":
            sub.add_argument("stage")
    args = parser.parse_args()
    if args.command == "start":
        start(args)
    elif args.command == "status":
        print(encode(replay_status(args.job_id), compact=True))
    else:
        recorded_folder(args.job_id)
        print(encode(runner.submit_file(args.job_id, args.stage), compact=True))


if __name__ == "__main__":
    main()
