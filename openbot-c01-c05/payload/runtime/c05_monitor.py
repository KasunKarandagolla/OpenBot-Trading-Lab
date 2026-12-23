"""Read-only OpenBot C05 WP1 status observer. No provider or evaluator calls."""
from __future__ import annotations
import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import time

ALIAS="BASIS_API_KEY2"
MODE="offline_fixture"
VERSION="c05-wp1-v3"
TABLES={"metadata","plans","active_state","observations","events","outbox","research_jobs"}
PHASES={"waiting","armed","awaiting_judgment","evaluating","handoff_pending","handed_off","terminal","validated"}
PROFILES={"sentinel","normal","hot","final"}
HEALTH={"authority_blocked","warming_up","gap","stale","review_required","dependency_paused","budget_blocked","judgment_pending","network_off","disk_error","owner_paused","gate_expired","expiry_unknown","invalidation_unknown","source_stale","sequence_exhausted","judgment_unresolved","final_blocked","provider_blocked"}
TERMINALS={"invalidated","expired","deferred","owner_cancelled","missed_move","sequence_exhausted","superseded","extra_cancel","operational_cancel"}
GATES=("readiness_potential","readiness","invalidation","expiry","dependencies","sequence","preconditions","entry","observations","side_region","extra_cancel","structural_gate","final_gate","wake")
MAX_JSON=8*1024*1024
SAFE_ID=re.compile(r"c05-[a-f0-9]{32}\Z")
SAFE_SYMBOL=re.compile(r"[A-Z0-9_]{2,40}\Z")
SAFE_HEX=re.compile(r"[a-f0-9]{64}\Z")
class MonitorError(ValueError): pass

def utc(ms):
    if type(ms) is not int or ms<0:return None
    try:return datetime.fromtimestamp(ms/1000,timezone.utc).isoformat(timespec="seconds").replace("+00:00","Z")
    except (OverflowError,OSError,ValueError):return None

def parse(raw):
    def pairs(values):
        out={}
        for k,v in values:
            if k in out:raise MonitorError("duplicate_json_key")
            out[k]=v
        return out
    def bad(_):raise MonitorError("nonfinite_json")
    if len(raw)>MAX_JSON:raise MonitorError("json_size_limit")
    try:
        v=json.loads(raw,object_pairs_hook=pairs,parse_constant=bad)
        if not isinstance(v,dict):raise MonitorError("expected_json_object")
        return v
    except (UnicodeError,ValueError,RecursionError) as exc:
        raise MonitorError("invalid_json") from exc

def hash_obj(v):
    return hashlib.sha256(json.dumps(v,sort_keys=True,ensure_ascii=False,separators=(",",":"),allow_nan=False).encode()).hexdigest()

def safe_path(path,name):
    p=Path(path).absolute()
    if p.name!=name or any(q.is_symlink() for q in (p,*p.parents)) or not p.is_file():raise MonitorError("missing_or_unapproved_path")
    return p

def enum(v,allowed):return v if isinstance(v,str) and v in allowed else "unknown"
def natural(v):return v if type(v) is int and v>=0 else None
def identifier(v,pattern):return v if isinstance(v,str) and pattern.fullmatch(v) else None
def tri(v):return "TRUE" if v is True else "FALSE" if v is False else "UNKNOWN"

def projected_plan(row,clock):
    p=parse(row["canonical_json"]);s=parse(row["checkpoint_json"])
    if hash_obj(p)!=row["digest"] or hash_obj(s)!=row["checkpoint_digest"] or s.get("plan_digest")!=row["digest"] or p.get("plan_id")!=row["plan_id"] or p.get("plan_revision")!=row["revision"] or s.get("phase")!=row["phase"]:
        raise MonitorError("checkpoint_or_plan_digest_mismatch")
    if s.get("checkpoint_version")!=1:raise MonitorError("unsupported_checkpoint")
    inst=p.get("instrument") or {};timing=p.get("timing") or {};result=s.get("last_results") or {}
    if not all(isinstance(x,dict) for x in (inst,timing,result)):raise MonitorError("malformed_plan_state")
    req=s.get("judgment_request")
    if req is not None and not isinstance(req,dict):raise MonitorError("malformed_judgment")
    pending=req is not None
    health=s.get("health")
    if not isinstance(health,list):raise MonitorError("malformed_health")
    expire=natural(timing.get("expiry_ms"))
    return {"plan_id":identifier(p.get("plan_id"),SAFE_ID),"revision":natural(row["revision"]),
      "symbol":identifier(inst.get("symbol"),SAFE_SYMBOL),"direction":enum(inst.get("direction"),{"long","short"}),
      "book":enum(inst.get("book"),{"tactical","swing"}),"disposition":enum(p.get("disposition"),{"plan","monitor_only","deferred"}),
      "lane":enum(inst.get("structural_lane"),{"15m","1h","4h","1d"}),
      "phase":enum(s.get("phase"),PHASES),"profile":enum(s.get("profile"),PROFILES),
      "health":sorted({enum(x,HEALTH) for x in health}),"episode":natural(s.get("episode")),
      "candidate_serial":natural(s.get("candidate_serial")),"active_diagnostic_event_id":identifier(s.get("active_diagnostic_event_id"),SAFE_HEX),
      "paused":s.get("paused") is True,"terminal_reason":enum(s["terminal_reason"],TERMINALS) if s.get("terminal_reason") else None,
      "last_evaluated_utc":utc(s.get("last_evaluated_ms")),"expiry_utc":utc(expire),
      "expiry_remaining_s_at_replay_clock":max(0,(expire-clock)//1000) if expire is not None else None,
      "judgment_pending":pending,"judgment_attempts":natural(s.get("judgment_attempts")),
      "judgment_deadline_utc":utc(req.get("deadline_ms")) if pending else None,
      "gates":{k:tri(result[k]) for k in GATES if k in result},
      "invalidation_latched":bool(s.get("first_invalidation")),
      "wake_count":natural(s.get("wake_count"))}

def replay_status(path,symbol=None,recent=8):
    """Normal SQLite read-only URI respects WAL; no Store init, DDL or evaluation."""
    p=safe_path(path,"c05_replay.sqlite")
    for suffix in ("-wal","-shm"):
        if Path(str(p)+suffix).is_symlink():raise MonitorError("symlink_sidecar")
    uri=p.as_uri()+"?mode=ro"
    with closing(sqlite3.connect(uri,uri=True,timeout=1,isolation_level=None)) as con:
        con.row_factory=sqlite3.Row
        con.execute("PRAGMA query_only=ON")
        con.execute("PRAGMA trusted_schema=OFF")
        con.execute("BEGIN")
        types={r[0]:r[1] for r in con.execute("SELECT name,type FROM sqlite_master WHERE name IN ('metadata','plans','active_state','observations','events','outbox','research_jobs')")}
        if types!={k:"table" for k in TABLES}:raise MonitorError("unsupported_database_schema")
        meta=dict(con.execute("SELECT k,v FROM metadata WHERE k IN ('mode','version','clock')"))
        if meta.get("mode")!=MODE or meta.get("version")!=VERSION:raise MonitorError("unsupported_or_live_database")
        try:clock=int(meta["clock"])
        except (KeyError,ValueError):raise MonitorError("invalid_clock") from None
        if clock<0 or utc(clock) is None:raise MonitorError("invalid_clock")
        plans=[];unreadable=0;phase_counts=Counter()
        # WP1 replay is bounded; do not read historical observations or raw provider payloads.
        rows=con.execute("SELECT p.plan_id,p.revision,p.digest,p.canonical_json,a.phase,a.checkpoint_digest,a.checkpoint_json FROM active_state a JOIN plans p ON p.plan_id=a.plan_id AND p.revision=a.revision ORDER BY p.plan_id LIMIT 512").fetchall()
        total=con.execute("SELECT count(*) FROM active_state").fetchone()[0]
        for row in rows:
            try:item=projected_plan(row,clock)
            except (ValueError,TypeError,KeyError,RecursionError,AttributeError):unreadable+=1;continue
            phase_counts[item["phase"]]+=1
            if not symbol or item["symbol"]==symbol:plans.append(item)
        # Limit timeline to append order. Outbox and requests are aggregate only.
        outbox=Counter()
        for r in con.execute("SELECT state,count(*) FROM outbox GROUP BY state"):
            outbox[enum(r[0],{"queued","delivered","revoked","acknowledged"})]+=r[1]
        jobs=Counter()
        for r in con.execute("SELECT status,count(*) FROM research_jobs GROUP BY status"):
            jobs[enum(r[0],{"staged","merged","expired","quota_blocked","mock_claimed","mock_uncertain","mock_accepted","mock_answered","mock_unanswered"})]+=r[1]
        events=[]
        if recent:
            for r in con.execute("SELECT event_id,plan_id,kind,detected_ms FROM events ORDER BY rowid DESC LIMIT ?",(recent,)):
                events.append({"event_id":identifier(r["event_id"],SAFE_HEX),"plan_id":identifier(r["plan_id"],SAFE_ID),
                    "kind":enum(r["kind"],{"judgment_requested","diagnostic_gate_met","revocation","source_invalidation"}),"detected_utc":utc(r["detected_ms"])})
        con.execute("COMMIT")
        return {"status":"degraded" if unreadable or total>len(rows) else "readable",
            "mode":MODE,"production_routable":False,"execution_authorized":False,"replay_clock_utc":utc(clock),
            "phase_counts":dict(phase_counts),"plans_total":total,"unreadable_plans":unreadable,"truncated":total>len(rows),
            "plans":plans,"outbox":outbox,"research_requests":jobs,"recent_events":events,
            "service_liveness":"not_measured_offline"}

def basis_status(path,limit=10000,now=None):
    """Only the existing shared daily ledger; no vault/session/config access."""
    if type(limit) is not int or not 1<=limit<=10000:raise MonitorError("invalid_local_limit")
    now=time.time() if now is None else now
    with safe_path(path,"daily.json").open("rb") as f:
        v=parse(f.read(MAX_JSON+1))
    day=datetime.fromtimestamp(now,timezone.utc).date().isoformat()
    if v.get("day")!=day:
        return {"status":"ledger_not_current","designated_alias":ALIAS,"ledger_day":"not_current_or_unknown","local_http_limit":limit,"local_used":None,"local_remaining":None,"provider_quota":"not_verified"}
    seed=natural(v.get("seed"));attempts=natural(v.get("http_attempts"))
    if seed is None or attempts is None:raise MonitorError("invalid_ledger_counters")
    cool=v.get("cooldown_until",0)
    if type(cool) not in (int,float) or not 0<=cool<1e12:raise MonitorError("invalid_cooldown")
    used=seed+attempts
    cooldown=cool>now
    return {"status":"local_cooldown" if cooldown else "local_exhausted" if used>=limit else "ledger_readable",
      "designated_alias":ALIAS,"ledger_day":day,"local_http_limit":limit,"local_used":used,"local_remaining":max(0,limit-used),
      "analytical_attempts":natural(v.get("analytical_attempts")),"overhead_attempts":natural(v.get("overhead_attempts")),
      "cooldown_until_utc":utc(int(cool*1000)) if cooldown else None,"provider_quota":"not_verified","provider_auth":"not_checked","provider_route_health":"not_measured"}

def snapshot(args):
    result={"observed_utc":utc(int(time.time()*1000)),"observer_only":True,"c05":{"status":"not_configured"},"basis":{"status":"not_configured","designated_alias":ALIAS}}
    if args.db:
        try:result["c05"]=replay_status(args.db,args.symbol,args.recent)
        except (MonitorError,sqlite3.Error,OSError,TypeError,ValueError):result["c05"]={"status":"unavailable","reason":"missing_busy_or_invalid_replay_database","mode":"unknown","production_routable":False}
    if args.basis_ledger:
        try:result["basis"]=basis_status(args.basis_ledger,args.basis_limit)
        except (MonitorError,OSError,TypeError,ValueError):result["basis"]={"status":"unavailable","reason":"missing_or_invalid_daily_ledger","designated_alias":ALIAS}
    return result

def display(v):
    c=v["c05"];b=v["basis"]
    out=[f"OPENBOT C05 | READ-ONLY OBSERVER | {v['observed_utc']}",f"C05: {c['status']} | {c.get('mode','not configured')} | NO EXECUTION"]
    if c.get("mode")==MODE:
        out.extend([f"Replay clock: {c['replay_clock_utc']} | live service heartbeat: NOT MEASURED",
                    f"Plans: {c['plans_total']} | unreadable: {c['unreadable_plans']} | truncated: {c['truncated']}",
                    "SYMBOL        SIDE    LANE BOOK     PROFILE  PHASE                   HEALTH / WHY WAIT"])
        for p in c["plans"]:
            blocker=p["terminal_reason"] or ",".join(p["health"]) or "none_reported"
            out.append(f"{(p['symbol'] or '-'):13} {p['direction']:7} {p['lane']:4} {p['book']:8} {p['profile']:8} {p['phase']:23} {blocker}")
            gt=" ".join(k+"="+val for k,val in p["gates"].items())
            out.append(f"  {p['plan_id'] or '?'} r{p['revision']} | episode {p['episode']} | expiry {p['expiry_utc'] or '-'} | judgment {p['judgment_attempts']} attempts, pending={p['judgment_pending']}")
            if gt:out.append("  "+gt)
        out.extend(["Outbox: "+str(c["outbox"]),"Research queue: "+str(c["research_requests"])])
        for e in c["recent_events"]:out.append(f"  {e['detected_utc']} {e['kind']} {(e['plan_id'] or '?')}")
    out.append(f"Basis: {b['status']} | designated vault alias: {ALIAS}")
    if "local_used" in b:out.append(f"Local HTTP accounting: {b['local_used']} / {b['local_http_limit']} | remaining: {b['local_remaining']} | cooldown: {b.get('cooldown_until_utc') or '-'}")
    out.append("Provider balance/authentication/live reachability NOT verified. Refresh reads local state only.")
    return "\n".join(out)

def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db",type=Path,help="existing disposable c05_replay.sqlite")
    p.add_argument("--basis-ledger",type=Path,help="existing host basis_private/daily.json (not vault)")
    p.add_argument("--basis-limit",type=int,default=10000,help="configured local daily HTTP limit")
    p.add_argument("--symbol",type=str.upper)
    p.add_argument("--recent",type=int,default=5)
    p.add_argument("--watch",type=int,metavar="SECONDS",help="repeat read-only snapshots; Ctrl+C stops observer only")
    p.add_argument("--json",action="store_true",help="one JSON record per snapshot; no raw evidence")
    a=p.parse_args(argv)
    if not (a.db or a.basis_ledger):p.error("provide --db and/or --basis-ledger")
    if not 1<=a.basis_limit<=10000 or not 0<=a.recent<=20 or a.watch is not None and not 2<=a.watch<=3600 or a.symbol and not SAFE_SYMBOL.fullmatch(a.symbol):p.error("invalid limits or symbol")
    try:
        while True:
            v=snapshot(a)
            print(json.dumps(v,ensure_ascii=True,allow_nan=False) if a.json else display(v),flush=True)
            if a.watch is None:return 2 if any(x["status"] in {"unavailable","degraded"} for x in (v["c05"],v["basis"])) else 0
            time.sleep(a.watch)
    except KeyboardInterrupt:return 0
if __name__=="__main__":raise SystemExit(main())
