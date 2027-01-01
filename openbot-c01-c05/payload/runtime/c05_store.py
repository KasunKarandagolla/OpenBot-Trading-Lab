"""Portable SQLite replay store. Single serialized reducer transaction, no network,
authority mutation, real dispatch, or trusted executor. WP2/3 must qualify service lock.
"""
from __future__ import annotations
from contextlib import contextmanager, closing
import json
from collections import OrderedDict
import c05_basis as basis
import sqlite3
from pathlib import Path

from c05_schema import MODE,VERSION,digest,strict_loads,validate_plan,validate_observation,LANES,expr_refs
from c05_engine import initial_state,reduce,mock_confirmation,required_metrics,shared_requirements,View,raw_stream,observation_stream

def dumps(v):return json.dumps(v,sort_keys=True,separators=(",",":"),ensure_ascii=False,allow_nan=False)
SCHEMA="""
CREATE TABLE IF NOT EXISTS metadata(k TEXT PRIMARY KEY,v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS plans(plan_id TEXT NOT NULL,revision INTEGER NOT NULL,digest TEXT NOT NULL,canonical_json TEXT NOT NULL,source_json TEXT NOT NULL,source_digest TEXT NOT NULL,validation_receipt_json TEXT NOT NULL,imported_ms INTEGER NOT NULL,PRIMARY KEY(plan_id,revision));
CREATE TABLE IF NOT EXISTS active_state(plan_id TEXT PRIMARY KEY,revision INTEGER NOT NULL,phase TEXT NOT NULL,checkpoint_json TEXT NOT NULL,checkpoint_digest TEXT NOT NULL,FOREIGN KEY(plan_id,revision) REFERENCES plans(plan_id,revision));
CREATE TABLE IF NOT EXISTS observations(event_id TEXT PRIMARY KEY,natural_key TEXT NOT NULL,stream_key TEXT NOT NULL,event_ms INTEGER NOT NULL,available_ms INTEGER NOT NULL,content_sha TEXT NOT NULL,quality TEXT NOT NULL,payload TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS obs_stream_time ON observations(stream_key,event_ms);
CREATE INDEX IF NOT EXISTS obs_available ON observations(available_ms);
CREATE INDEX IF NOT EXISTS obs_natural ON observations(natural_key);
CREATE TABLE IF NOT EXISTS pinned_observations(event_id TEXT PRIMARY KEY REFERENCES observations(event_id));
CREATE TABLE IF NOT EXISTS coverage(plan_id TEXT,revision INTEGER,stream_key TEXT,verified_through_ms INTEGER,last_checked_ms INTEGER,metadata_json TEXT NOT NULL,PRIMARY KEY(plan_id,revision,stream_key));
CREATE TABLE IF NOT EXISTS events(event_id TEXT PRIMARY KEY,plan_id TEXT NOT NULL,revision INTEGER NOT NULL,kind TEXT NOT NULL,occurred_ms INTEGER NOT NULL,detected_ms INTEGER NOT NULL,digest TEXT NOT NULL,payload TEXT NOT NULL,FOREIGN KEY(plan_id,revision) REFERENCES plans(plan_id,revision));
CREATE TABLE IF NOT EXISTS outbox(event_id TEXT PRIMARY KEY,state TEXT NOT NULL,attempts INTEGER NOT NULL DEFAULT 0,consumer_id TEXT,ack_digest TEXT,updated_ms INTEGER NOT NULL,FOREIGN KEY(event_id) REFERENCES events(event_id));
CREATE TABLE IF NOT EXISTS research_jobs(request_id TEXT PRIMARY KEY,merged_into TEXT,status TEXT NOT NULL,request_json TEXT NOT NULL,digest TEXT NOT NULL,expires_ms INTEGER NOT NULL,accepted_run_id TEXT,claim_ms INTEGER,outcome TEXT,attempts INTEGER NOT NULL DEFAULT 0,next_retry_ms INTEGER,FOREIGN KEY(merged_into) REFERENCES research_jobs(request_id));
"""
class Store:
    def __init__(self,path,*,max_active=64,max_symbols=32,max_observations=100000,max_db_bytes=250*1024*1024):
        self.path=Path(path)
        if any(p.is_symlink() for p in (self.path.absolute(),*self.path.absolute().parents,Path(str(self.path)+"-wal"),Path(str(self.path)+"-shm"))):raise ValueError("symlink database path")
        # Explicitly distinct DB: never reuse existing research SQLite.
        if self.path.name!="c05_replay.sqlite":raise ValueError("WP1 database must be named c05_replay.sqlite")
        self.path.parent.mkdir(parents=True,exist_ok=True)
        self.conn=sqlite3.connect(self.path,timeout=5,isolation_level=None)
        self.conn.row_factory=sqlite3.Row
        self._static_cache=OrderedDict();self.max_active=max_active;self.max_symbols=max_symbols;self.max_observations=max_observations;self.max_db_bytes=max_db_bytes
        try:
            self.conn.execute("PRAGMA busy_timeout=5000");self.conn.execute("PRAGMA foreign_keys=ON")
            tables={r[0] for r in self.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if tables and "metadata" not in tables:raise ValueError("not an existing C05 replay database")
            if tables:
                marker=self.conn.execute("SELECT v FROM metadata WHERE k='mode'").fetchone()
                if not marker or marker[0]!=MODE:raise ValueError("database mode not offline")
                ver=self.conn.execute("SELECT v FROM metadata WHERE k='version'").fetchone()
                if not ver or ver[0]!=VERSION:raise ValueError("unknown checkpoint version")
            self.conn.execute("PRAGMA journal_mode=WAL");self.conn.execute("PRAGMA synchronous=FULL")
            self.conn.executescript(SCHEMA)
            with self.tx():
                self.conn.execute("INSERT OR IGNORE INTO metadata VALUES('mode',?)",(MODE,))
                self.conn.execute("INSERT OR IGNORE INTO metadata VALUES('version',?)",(VERSION,))
                self.conn.execute("INSERT OR IGNORE INTO metadata VALUES('clock','0')")
            self.verify()
        except BaseException:self.conn.close();raise
    def close(self):self.conn.close()
    def __enter__(self):return self
    def __exit__(self,*exc):self.close()
    @contextmanager
    def tx(self):
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.conn.execute("COMMIT")
        except BaseException:
            if self.conn.in_transaction:self.conn.execute("ROLLBACK")
            raise
    def _clock(self,now):
        if type(now) is not int or now<0:raise ValueError("explicit integer UTC clock")
        prev=int(self.conn.execute("SELECT v FROM metadata WHERE k='clock'").fetchone()[0])
        if now<prev:raise ValueError("clock moved backwards")
        self.conn.execute("UPDATE metadata SET v=? WHERE k='clock'",(str(now),))
    def _bound(self):
        # Retention is fail-closed at cap, no destructive pruning of needed history.
        size=sum(p.stat().st_size for p in (self.path,Path(str(self.path)+"-wal")) if p.exists())
        if size>self.max_db_bytes:raise ValueError("offline DB budget exceeded; archive safely")
        count=self.conn.execute("SELECT count(*) FROM observations").fetchone()[0]
        if count>self.max_observations:raise ValueError("observation ceiling exceeded; no partial commit")
    def _rows(self):
        return self.conn.execute("SELECT p.*,a.checkpoint_json,a.checkpoint_digest FROM active_state a JOIN plans p ON p.plan_id=a.plan_id AND p.revision=a.revision ORDER BY p.plan_id").fetchall()
    def _read(self,row):
        key=tuple(row[k] for k in ("digest","source_digest","canonical_json","source_json","validation_receipt_json"))
        if key not in self._static_cache:
            p,packet,receipt=(strict_loads(row[k]) for k in ("canonical_json","source_json","validation_receipt_json"))
            if digest(p)!=row["digest"] or digest(packet)!=row["source_digest"] or receipt!=validate_plan(p,packet,receipt["created_ms"]) or not receipt["valid_shape"]:raise ValueError("stored plan/fixture/receipt integrity mismatch")
            self._static_cache[key]=(p,packet,receipt)
            if len(self._static_cache)>128:self._static_cache.popitem(last=False)
        p,packet,receipt=self._static_cache[key];self._static_cache.move_to_end(key)
        st=strict_loads(row["checkpoint_json"])
        if st["plan_digest"]!=row["digest"] or st["checkpoint_version"]!=1 or digest(st)!=row["checkpoint_digest"]:raise ValueError("stored checkpoint integrity mismatch")
        return p,packet,receipt,st
    def _history_requirements(self,entries,now):
        # Closed history retained across terminal states for late invalidation;
        # snapshot sequences retain event history instead of latest-only pruning.
        needs={}
        for p,packet,receipt,st in entries:
            if p["timing"] is None:continue
            seq=p["rules"]["sequence"];path_ids=set()
            if seq:
                path_ids=expr_refs(seq["reset_if"])
                for stage in seq["stages"]:path_ids.update(expr_refs(stage["when"]))
            path_ids.update(expr_refs(p["rules"]["extra_cancel"]))
            for r in receipt["effective_data_requirements"]:
                key=raw_stream(r);kind=key[1];lane=key[2]
                start=None
                if lane:
                    n=r["warmup"];step=LANES[lane]
                    if isinstance(n,str):n=(7 if n=="weekly_utc" else 1)*86400000//step+1
                    start=max(0,min(packet["source"]["source_cutoff_ms"],st["activation_ms"],now-r["max_age_ms"])-(n+2)*step)
                elif r["metric_id"] in path_ids:start=max(0,st["activation_ms"]-r["max_age_ms"])
                k=digest(key)
                if k not in needs:needs[k]=start
                elif start is not None:needs[k]=start if needs[k] is None else min(needs[k],start)
        return needs
    def _history(self,needs,now):
        out=[]
        for key,start in needs.items():
            if start is None:
                rows=self.conn.execute("SELECT * FROM observations WHERE stream_key=? AND available_ms<=? AND event_ms=(SELECT max(event_ms) FROM observations WHERE stream_key=? AND available_ms<=?)",(key,now,key,now))
            else:
                rows=self.conn.execute("SELECT * FROM observations WHERE stream_key=? AND event_ms>=? AND available_ms<=?",(key,start,now))
            for row in rows:
                o=validate_observation(strict_loads(row["payload"]))
                if o["event_id"]!=row["event_id"] or o["source_sha256"]!=row["content_sha"] or digest(observation_stream(o))!=row["stream_key"]:raise ValueError("stored observation integrity mismatch")
                out.append(o)
        return out
    def _pin(self,refs):
        for ref in refs:self.conn.execute("INSERT OR IGNORE INTO pinned_observations SELECT event_id FROM observations WHERE event_id=?",(ref,))
    def _prune(self,changed,needs):
        for key in changed:
            if key in needs and needs[key] is not None:continue
            self.conn.execute("DELETE FROM observations WHERE stream_key=? AND event_ms<(SELECT max(event_ms) FROM observations WHERE stream_key=?) AND NOT EXISTS(SELECT 1 FROM pinned_observations p JOIN observations a ON a.event_id=p.event_id WHERE a.natural_key=observations.natural_key)",(key,key))
    def verify(self):
        if self.conn.execute("PRAGMA quick_check").fetchone()[0]!="ok":raise ValueError("SQLite integrity failure")
        for row in self._rows():self._read(row)
        for row in self.conn.execute("SELECT * FROM plans"):
            p,packet,r=(strict_loads(row[k]) for k in ("canonical_json","source_json","validation_receipt_json"))
            if digest(p)!=row["digest"] or digest(packet)!=row["source_digest"] or r!=validate_plan(p,packet,r["created_ms"]):raise ValueError("archived plan integrity")
        if self.conn.execute("PRAGMA foreign_key_check").fetchone():raise ValueError("foreign key integrity failure")
        # Stored payloads/digests checked on restart, not just SQLite structure.
        for row in self.conn.execute("SELECT event_id,content_sha,payload FROM observations"):
            o=validate_observation(strict_loads(row["payload"]))
            if o["event_id"]!=row["event_id"] or o["source_sha256"]!=row["content_sha"]:raise ValueError("stored observation digest")
        for table,idcol,payload in (("events","event_id","payload"),("research_jobs","request_id","request_json")):
            for row in self.conn.execute(f"SELECT {idcol},digest,{payload} FROM {table}"):
                v=strict_loads(row[payload])
                if v[idcol]!=row[idcol] or digest(v)!=row["digest"]:raise ValueError("stored event/request digest")
    def import_plan(self,p,packet,receipt,now):
        # Never trust a provided receipt; reproduce exactly. Not live activation.
        if receipt!=validate_plan(p,packet,receipt["created_ms"]) or not receipt["valid_shape"] or receipt["mode"]!=MODE or receipt["allowed_authority"]!="offline_diagnostic_only" or receipt["handoff_possible"] is not False:
            raise ValueError("invalid or non-portable receipt")
        if receipt["created_ms"]>now:raise ValueError("future receipt")
        with self.tx():
            self._clock(now);self._bound()
            existing=self.conn.execute("SELECT * FROM plans WHERE plan_id=? AND revision=?",(p["plan_id"],p["plan_revision"])).fetchone()
            if existing:
                if existing["digest"]!=receipt["plan_digest"] or existing["source_digest"]!=receipt["source_binding_digest"]:raise ValueError("immutable plan revision collision")
                return False
            before=[self._read(r) for r in self._rows()];old=next((x for x in before if x[0]["plan_id"]==p["plan_id"]),None)
            if old:
                op,opacket,orr,ost=old
                if p["plan_revision"]<=op["plan_revision"] or digest(packet)!=digest(opacket):raise ValueError("source/revision change requires WP2 authority")
            active=[x for x in before if x[3]["terminal_reason"] is None and x[0]["plan_id"]!=p["plan_id"]]
            if len(active)>=self.max_active and p["disposition"]!="deferred":raise ValueError("active plan bound; defer import explicitly")
            symbols={r["symbol"] for x in active for r in x[2]["effective_data_requirements"]}|{r["symbol"] for r in receipt["effective_data_requirements"]}
            if len(symbols)>self.max_symbols:raise ValueError("symbol bound; defer import explicitly")
            st=initial_state(p,receipt,now)
            if old:
                # A C05 revision cannot resurrect a terminated C04 thesis or
                # erase a latch/research episode/confirmation attempt budget.
                for k in ("first_invalidation","expired_at_ms","terminal_reason","terminal_at_ms","wake_latched","wake_count","last_wake_ms","dependency_latches","judgment_attempts","judgment_started_ms","paused"):
                    st[k]=ost[k]
                st["episode"]=ost["episode"]+1
                if st["terminal_reason"]:st["phase"]="terminal"
                self._revoke(op["plan_id"],op["plan_revision"],now,"superseded")
            if p["disposition"]=="deferred":st["phase"]="terminal";st["terminal_reason"]="deferred"
            self.conn.execute("INSERT INTO plans VALUES(?,?,?,?,?,?,?,?)",(p["plan_id"],p["plan_revision"],receipt["plan_digest"],dumps(p),dumps(packet),receipt["source_binding_digest"],dumps(receipt),now))
            self._save(p,st)
        return True
    def _save(self,p,st):
        self.conn.execute("INSERT INTO active_state VALUES(?,?,?,?,?) ON CONFLICT(plan_id) DO UPDATE SET revision=excluded.revision,phase=excluded.phase,checkpoint_json=excluded.checkpoint_json,checkpoint_digest=excluded.checkpoint_digest",
                         (p["plan_id"],p["plan_revision"],st["phase"],dumps(st),digest(st)))
        for k,c in st["coverage"].items():
            self.conn.execute("INSERT INTO coverage VALUES(?,?,?,?,?,?) ON CONFLICT(plan_id,revision,stream_key) DO UPDATE SET verified_through_ms=excluded.verified_through_ms,last_checked_ms=excluded.last_checked_ms,metadata_json=excluded.metadata_json",
                (p["plan_id"],p["plan_revision"],k,c["verified_through_ms"],c["last_checked_ms"],dumps(c)))
    def _obs(self,o,now):
        validate_observation(o)
        if o["available_ms"]>now:raise ValueError("future availability cannot enter current batch")
        prior=self.conn.execute("SELECT payload FROM observations WHERE event_id=?",(o["event_id"],)).fetchone()
        if prior:
            # Duplicate normalized payload is idempotent. Never rewrite prior clocks.
            old=strict_loads(prior[0])
            if old["source_sha256"]!=o["source_sha256"]:raise ValueError("observation collision")
            return False
        self.conn.execute("INSERT INTO observations VALUES(?,?,?,?,?,?,?,?)",(o["event_id"],o["natural_key"],digest(observation_stream(o)),o["event_ms"],o["available_ms"],o["source_sha256"],o["quality"],dumps(o)))
        return True
    def _event(self,p,e,now,deliver=False):
        h=digest(e);old=self.conn.execute("SELECT digest FROM events WHERE event_id=?",(e["event_id"],)).fetchone()
        if old:
            if old[0]!=h:raise ValueError("immutable event collision")
            return False
        self.conn.execute("INSERT INTO events VALUES(?,?,?,?,?,?,?,?)",(e["event_id"],p["plan_id"],p["plan_revision"],e["kind"],e.get("occurred_ms",e.get("observed_ms",now)),now,h,dumps(e)))
        self._pin(e.get("evidence_refs",[]))
        if deliver:self.conn.execute("INSERT INTO outbox(event_id,state,updated_ms) VALUES(?,'queued',?)",(e["event_id"],now))
        return True
    def _request(self,r):
        h=digest(r);old=self.conn.execute("SELECT digest FROM research_jobs WHERE request_id=?",(r["request_id"],)).fetchone()
        if old:
            if old[0]!=h:raise ValueError("immutable wake collision")
            return False
        self.conn.execute("INSERT INTO research_jobs(request_id,status,request_json,digest,expires_ms) VALUES(?,'staged',?,?,?)",(r["request_id"],dumps(r),h,r["expires_ms"]))
        self._pin(r.get("evidence_refs",[]))
        return True
    def _disputed(self,ref):
        o=self.conn.execute("SELECT * FROM observations WHERE event_id=?",(ref,)).fetchone()
        if o is None:return True
        peers=self.conn.execute("SELECT payload FROM observations WHERE natural_key=? AND event_id!=?",(o["natural_key"],ref)).fetchall()
        if not peers:return False
        v=strict_loads(o["payload"])
        if v["data_kind"]!="specialist.fact":return True
        # Nonqualifying earlier retries need not revoke a later qualified fact;
        # newer failure or any contradictory qualified value does.
        for peer in peers:
            q=strict_loads(peer[0])
            if q["values"]["status"]=="qualified_mock" and q["values"]["value"]!=v["values"]["value"]:return True
            if q["available_ms"]>=v["available_ms"]:return True
        return False
    def _revoke(self,pid,rev,now,reason):
        rows=self.conn.execute("SELECT e.*,o.state FROM events e JOIN outbox o USING(event_id) WHERE e.plan_id=? AND e.revision=? AND o.state IN ('queued','delivered')",(pid,rev)).fetchall()
        for r in rows:
            original=strict_loads(r["payload"])
            self.conn.execute("UPDATE outbox SET state='revoked',updated_ms=? WHERE event_id=?",(now,r["event_id"]))
            if original["kind"]=="diagnostic_gate_met":
                e={**original,"kind":"revocation","event_id":digest([original["event_id"],"revocation"]),"supersedes_event_id":original["event_id"],
                   "scenario_status":reason,"issued_ms":now,"evaluated_ms":now,"valid_until_ms":now,"execution_authorized":False,"production_routable":False}
                p={"plan_id":pid,"plan_revision":rev};self._event(p,e,now,False)
    def batch(self,observations,now):
        if type(observations) is not list or len(observations)>10000:raise ValueError("bounded observation batch")
        with self.tx():
            self._clock(now);self._bound()
            for o in observations:self._obs(o,now)
            entries=[self._read(row) for row in self._rows()]
            needs=self._history_requirements(entries,now)
            history=self._history(needs,now)
            out=[];reqs=[];view=View(history,now)
            for p,packet,receipt,st in entries:
                ns,evs,rs=reduce(p,packet,receipt,st,history,now,shared_view=view,_static_verified=True)
                for e in evs:
                    if self._event(p,e,now,e["kind"]=="diagnostic_gate_met"):out.append(e)
                for r in rs:
                    if self._request(r):reqs.append(r)
                # Recheck offline diagnostic TTL/gate before any future delivery.
                pending=self.conn.execute("SELECT e.payload FROM events e JOIN outbox o USING(event_id) WHERE e.plan_id=? AND e.revision=? AND o.state IN ('queued','delivered')",(p["plan_id"],p["plan_revision"])).fetchall()
                for x in pending:
                    e=strict_loads(x[0]);rr=ns["last_results"]
                    if ns["terminal_reason"] or ns["paused"] or "gate_expired" in ns["health"] or now>=e["valid_until_ms"] or e["episode_id"]!=ns["episode"] or e["event_id"]!=ns["active_diagnostic_event_id"] or rr.get("structural_gate") is not True or rr.get("readiness") is not True or rr.get("side_region") is not True or rr.get("expiry") is not False or rr.get("final_gate") is not True or rr.get("final_missing") or any(self._disputed(ref) for ref in e["evidence_refs"]):
                        self._revoke(p["plan_id"],p["plan_revision"],now,"diagnostic_no_longer_current")
                        ns["active_diagnostic_event_id"]=None;ns["diagnostic_emitted"]=False
                        if ns["phase"]=="handoff_pending":ns["phase"]="waiting"
                        break
                self._save(p,ns)
            # Never delete bar/OI path evidence, even for late arrivals outside
            # current plans. Latest-only snapshots discard unreferenced ticks.
            changed={digest(observation_stream(o)) for o in observations if o["lane"] is None}
            self._prune(changed,needs);self._bound()
            self.conn.execute("UPDATE research_jobs SET status='expired' WHERE status IN ('staged','merged','quota_blocked') AND expires_ms<=?",(now,))
            return {"events":out,"research_requests":reqs,"mode":MODE,"production_routable":False}
    def control(self,pid,action,now):
        if action not in ("pause","resume","cancel"):raise ValueError("control action")
        with self.tx():
            self._clock(now);row=next((r for r in self._rows() if r["plan_id"]==pid),None)
            if row is None:raise ValueError("plan missing")
            p,packet,receipt,s=self._read(row)
            if action=="resume" and s["terminal_reason"]:raise ValueError("terminal plan cannot resume")
            if action=="cancel":s["terminal_reason"]=s["terminal_reason"] or "owner_cancelled";s["terminal_at_ms"]=s["terminal_at_ms"] if s["terminal_at_ms"] is not None else now;s["phase"]="terminal"
            elif action=="pause":s["paused"]=True
            else:s["paused"]=False
            if action!="resume":
                s["confirmations"]={};s["judgment_request"]=None;self._revoke(pid,p["plan_revision"],now,action);s["active_diagnostic_event_id"]=None;s["diagnostic_emitted"]=False
                if action=="pause":s["phase"]="waiting"
            self._save(p,s)
    def reserve_mock_fetch(self,pid,metric_id,now):
        """Simulated scheduler reservation only; no network. Exact metric key can share a reservation."""
        with self.tx():
            self._clock(now);entries=[self._read(r) for r in self._rows()]
            item=next((x for x in entries if x[0]["plan_id"]==pid),None)
            if item is None:raise ValueError("unknown plan")
            p,packet,receipt,s=item
            rr=next((r for r in required_metrics(receipt,s["profile"],s["phase"]=="evaluating") if r["metric_id"]==metric_id),None)
            if not rr or rr["max_calls"] is None or s["terminal_reason"] or s["paused"] or now>=p["timing"]["expiry_ms"] or (rr["profile"]!="sentinel" and now<s["activation_ms"]):return {"reserved":False,"reason":"not due/eligible bounded fetch"}
            b=s["fetch_budget"].setdefault(metric_id,{"calls":0,"last_ms":None,"exhausted":False})
            if b["calls"]>=rr["max_calls"]:
                b["exhausted"]=True;self._save(p,s);return {"reserved":False,"reason":"budget_exhausted"}
            interval=max(rr["min_interval_ms"] or 1,rr["poll_ms"] or 1)
            if b["last_ms"] is not None and now-b["last_ms"]<interval:return {"reserved":False,"reason":"throttled"}
            specialty=rr["capability"].startswith("basis.")
            if specialty:
                m=next(m for m in p["metrics"] if m["id"]==metric_id)
                demand=basis.demand(m,now)
                if demand is None:return {"reserved":False,"reason":"window_unavailable"}
                if demand["window_end_ms"] is not None and View(self._history({digest(raw_stream(rr)):None},now),now).metric(m,now) is not None:return {"reserved":False,"reason":"cached"}
                day=now//86400000
                used=self.conn.execute("SELECT v FROM metadata WHERE k='basis_mock_usage'").fetchone()
                usage=strict_loads(used[0]) if used else {}
                count=usage.get("count",0) if usage.get("day")==day else 0
                if count>=basis.MOCK_DAILY_LIMIT:return {"reserved":False,"reason":"basis_mock_daily_budget"}
                # One reservation per compatible window, throttled on canonical metric
                # as well; not a claim of actual provider HTTP accounting.
                key="fetch:"+demand["operation_key"]
            else:key="fetch:"+rr["key"]
            prev=self.conn.execute("SELECT v FROM metadata WHERE k=?",(key,)).fetchone()
            if prev and now-int(prev[0])<interval:return {"reserved":False,"reason":"shared_reservation_pending"}
            self.conn.execute("INSERT INTO metadata VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",(key,str(now)))
            if specialty:self.conn.execute("INSERT INTO metadata VALUES('basis_mock_usage',?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",(dumps({"day":day,"count":count+1}),))
            b["calls"]+=1;b["last_ms"]=now;b["exhausted"]=b["calls"]>=rr["max_calls"];self._save(p,s)
            return {"reserved":True,"mode":MODE,"metric_key":rr["key"],"calls":b["calls"]}
    def complete_mock_judgment(self,pid,request,verdicts,now):
        self.batch([],now)
        with self.tx():
            self._clock(now);row=next((r for r in self._rows() if r["plan_id"]==pid),None)
            if not row:raise ValueError("plan missing")
            p,packet,receipt,s=self._read(row)
            self._save(p,mock_confirmation(s,request,verdicts,now))
    def deliver_mock(self,event_id,now):
        # Re-evaluate current all gates before returning any staged diagnostic.
        self.batch([],now)
        with self.tx():
            self._clock(now)
            row=self.conn.execute("SELECT e.payload,o.state FROM events e JOIN outbox o USING(event_id) WHERE event_id=?",(event_id,)).fetchone()
            if not row or row["state"] not in ("queued","delivered"):raise ValueError("not currently deliverable")
            e=strict_loads(row["payload"])
            if e["kind"]!="diagnostic_gate_met" or e["execution_authorized"] is not False or e["production_routable"] is not False:raise ValueError("not diagnostic")
            self.conn.execute("UPDATE outbox SET state='delivered',attempts=attempts+1,updated_ms=? WHERE event_id=?",(now,event_id))
            return e
    def ack_mock(self,event_id,consumer_id,ack,now):
        if consumer_id!="offline_mock":raise ValueError("only mock receiver")
        h=digest(ack)
        self.batch([],now)
        with self.tx():
            self._clock(now);r=self.conn.execute("SELECT * FROM outbox WHERE event_id=?",(event_id,)).fetchone()
            if r is None:raise ValueError("unknown event")
            if r["state"]=="acknowledged":
                if r["consumer_id"]!=consumer_id or r["ack_digest"]!=h:raise ValueError("ack conflict")
                return False
            if r["state"]!="delivered":raise ValueError("not delivered")
            e=strict_loads(self.conn.execute("SELECT payload FROM events WHERE event_id=?",(event_id,)).fetchone()[0])
            if now>=e["valid_until_ms"]:raise ValueError("expired ACK; no acceptance implied")
            if ack!={"event_id":event_id,"accepted_diagnostic":True}:raise ValueError("ack exact diagnostic identity")
            self.conn.execute("UPDATE outbox SET state='acknowledged',consumer_id=?,ack_digest=?,updated_ms=? WHERE event_id=?",(consumer_id,h,now,event_id))
            for row in self._rows():
                if row["plan_id"]==e["plan_id"] and row["revision"]==e["plan_revision"]:
                    p,packet,r,st=self._read(row);st["diagnostic_acknowledged"]=True;st["active_diagnostic_event_id"]=None;st["diagnostic_emitted"]=False
                    if st["terminal_reason"] is None:st["phase"]="handed_off"
                    self._save(p,st)
            return True
    def coalesce(self,now,window_ms=60000):
        """Explicit offline queue compaction, no scope escalation or launch."""
        with self.tx():
            self._clock(now)
            rows=self.conn.execute("SELECT * FROM research_jobs WHERE status='staged' AND expires_ms>? ORDER BY request_id",(now,)).fetchall()
            buckets={}
            for r in rows:
                q=strict_loads(r["request_json"])
                if self.conn.execute("SELECT 1 FROM research_jobs WHERE merged_into=?",(q["request_id"],)).fetchone():continue
                key=(q["scope"],q["merge_key"],q["policy_id"],q["urgency"],q.get("cause_digest",q["request_id"]),tuple(sorted(q["symbols"])),tuple(sorted(q["lanes"])),tuple(sorted({s["source_run_id"] for s in q["current_source_refs"]})))
                buckets.setdefault(key,[]).append(q)
            parents=[]
            for qs in buckets.values():
                qs.sort(key=lambda q:q["created_ms"])
                while qs:
                    start=qs[0]["created_ms"];group=[q for q in qs if q["created_ms"]-start<=window_ms];qs=qs[len(group):]
                    if len(group)<2:continue
                    def uniq(items):return list({digest(i):i for i in items}.values())
                    parent={**group[0],"request_id":digest(["merge",sorted(q["request_id"] for q in group)]),"created_ms":now,
                        "triggering_event_ms":min(q["triggering_event_ms"] for q in group),"available_ms":now,"expires_ms":min(q["expires_ms"] for q in group),
                        "symbols":sorted({x for q in group for x in q["symbols"]}),"lanes":sorted({x for q in group for x in q["lanes"]}),
                        "questions":uniq([x for q in group for x in q["questions"]]),"reason":"compatible staged questions",
                        "origin_event_ids":uniq([x for q in group for x in q["origin_event_ids"]]),"origin_plan_refs":uniq([x for q in group for x in q["origin_plan_refs"]]),
                        "evidence_refs":uniq([x for q in group for x in q["evidence_refs"]]),"current_source_refs":uniq([x for q in group for x in q["current_source_refs"]])}
                    self._request(parent)
                    for q in group:self.conn.execute("UPDATE research_jobs SET status='merged',merged_into=? WHERE request_id=?",(parent["request_id"],q["request_id"]))
                    parents.append(parent)
            return parents
    def claim_mock_research(self,request_id,now):
        """Simulate an admission claim. No process launch or actual research API."""
        with self.tx():
            self._clock(now)
            if self.conn.execute("SELECT 1 FROM research_jobs WHERE status IN ('mock_claimed','mock_uncertain')").fetchone():return {"claimed":False,"reason":"mock_claim_unresolved"}
            row=self.conn.execute("SELECT * FROM research_jobs WHERE request_id=?",(request_id,)).fetchone()
            if not row or row["status"] not in ("staged","quota_blocked") or row["expires_ms"]<=now:return {"claimed":False,"reason":"not_staged_or_expired"}
            if row["next_retry_ms"] is not None and row["next_retry_ms"]>now:return {"claimed":False,"reason":"backoff"}
            quota=self.conn.execute("SELECT v FROM metadata WHERE k='mock_quota_until'").fetchone()
            if quota and int(quota[0])>now:return {"claimed":False,"reason":"quota_blocked"}
            q=strict_loads(row["request_json"]);scope=q["scope"];cool={"targeted":900000,"partial":3600000,"complete":14400000}[scope];cap={"targeted":6,"partial":3,"complete":1}[scope]
            accepted=[(r,strict_loads(r["request_json"])) for r in self.conn.execute("SELECT * FROM research_jobs WHERE accepted_run_id IS NOT NULL")]
            if sum(x["scope"]==scope and r["claim_ms"]//86400000==now//86400000 for r,x in accepted)>=cap:return {"claimed":False,"reason":"daily_mock_budget"}
            if any(x["scope"]==scope and x["merge_key"]==q["merge_key"] and now-r["claim_ms"]<cool for r,x in accepted):return {"claimed":False,"reason":"cooldown"}
            self.conn.execute("UPDATE research_jobs SET status='mock_claimed',claim_ms=?,attempts=attempts+1 WHERE request_id=?",(now,request_id))
            return {"claimed":True,"request_id":request_id,"mode":MODE}
    def resolve_mock_research(self,request_id,outcome,now,run_id=None):
        """An uncertain mock claim remains blocked until exact reconciliation."""
        if outcome not in ("accepted","uncertain","failed","quota"):raise ValueError("mock outcome")
        if outcome=="accepted" and (not isinstance(run_id,str) or not run_id.startswith("mock-")):raise ValueError("only synthetic run association")
        if outcome!="accepted" and run_id is not None:raise ValueError("run association on nonaccepted outcome")
        with self.tx():
            self._clock(now);r=self.conn.execute("SELECT * FROM research_jobs WHERE request_id=?",(request_id,)).fetchone()
            if not r or r["status"] not in ("mock_claimed","mock_uncertain"):raise ValueError("no matching mock claim")
            if outcome=="accepted":
                if self.conn.execute("SELECT 1 FROM research_jobs WHERE accepted_run_id=?",(run_id,)).fetchone():raise ValueError("run already associated")
                self.conn.execute("UPDATE research_jobs SET status='mock_accepted',accepted_run_id=?,outcome=? WHERE request_id=?",(run_id,outcome,request_id))
            elif outcome=="uncertain":self.conn.execute("UPDATE research_jobs SET status='mock_uncertain',outcome=? WHERE request_id=?",(outcome,request_id))
            else:
                backoff=min(3600000,60000*2**min(r["attempts"],6))
                status="expired" if r["expires_ms"]<=now else "quota_blocked" if outcome=="quota" else "staged"
                self.conn.execute("UPDATE research_jobs SET status=?,outcome=?,next_retry_ms=? WHERE request_id=?",(status,outcome,now+backoff,request_id))
                if outcome=="quota":self.conn.execute("INSERT INTO metadata VALUES('mock_quota_until',?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",(str(now+backoff),))
    def finish_mock_research(self,request_id,run_id,answered,now):
        if type(answered) is not bool:raise ValueError("exact mock answer flag")
        with self.tx():
            self._clock(now);r=self.conn.execute("SELECT * FROM research_jobs WHERE request_id=?",(request_id,)).fetchone()
            if not r or r["status"]!="mock_accepted" or r["accepted_run_id"]!=run_id:raise ValueError("run association mismatch")
            self.conn.execute("UPDATE research_jobs SET status=?,outcome=? WHERE request_id=?",("mock_answered" if answered else "mock_unanswered","answered" if answered else "question_unanswered",request_id))
    def status(self):
        plans=[]
        for r in self._rows():
            p,packet,receipt,s=self._read(r)
            plans.append(dict(plan_id=p["plan_id"],revision=p["plan_revision"],symbol=p["instrument"]["symbol"] if p["instrument"] else None,
                              disposition=p["disposition"],phase=s["phase"],health=s["health"],profile=s["profile"],state=s))
        return dict(mode=MODE,production_routable=False,execution_authorized=False,plans=plans,
            observations=self.conn.execute("SELECT count(*) FROM observations").fetchone()[0],
            conflicts=self.conn.execute("SELECT count(*) FROM (SELECT natural_key FROM observations GROUP BY natural_key HAVING count(*)>1)").fetchone()[0],
            outbox=[dict(r) for r in self.conn.execute("SELECT * FROM outbox ORDER BY event_id")],
            research_requests=[dict(r) for r in self.conn.execute("SELECT request_id,status,merged_into,expires_ms FROM research_jobs ORDER BY request_id")])
    def requirements(self):
        req=[]
        for r in self._rows():
            p,packet,receipt,s=self._read(r)
            if not s["terminal_reason"]:req.extend(required_metrics(receipt,s["profile"],s["phase"]=="evaluating"))
        return json.loads(dumps(shared_requirements(req)))
    def backup(self,destination):
        target=Path(destination)
        if target.exists():raise ValueError("backup destination already exists")
        with closing(sqlite3.connect(target)) as c:self.conn.backup(c)
