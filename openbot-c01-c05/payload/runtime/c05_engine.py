"""Pure, clock-injected C05 WP1 reducer. No model, exchange, filesystem or live authority.
All events are offline diagnostic suggestions, never orders or qualified candidates.
"""
from __future__ import annotations
import copy
import operator
import statistics
from bisect import bisect_right
import c05_basis as basis
import json
from decimal import Decimal, localcontext

import c03_math as cm
import analytical_microstructure as am
from c05_schema import (LANES, MODE, VERSION, CATALOG, digest, decimal_text, metric_key, leaves,
    source_nodes, packet_conditions, expr_refs, validate_observation)

OPS={"gt":operator.gt,"gte":operator.ge,"lt":operator.lt,"lte":operator.le,"eq":operator.eq}
def tri_all(vals):
    vals=list(vals);return False if False in vals else None if None in vals else True
def tri_any(vals):
    vals=list(vals);return True if True in vals else None if None in vals else False
def tri_not(v):return None if v is None else not v
def due(t,step):return ((t+1)//step)*step-1
def metric_value(v,rows):
    if v is None:return None
    return dict(value=decimal_text(v),event_ms=rows[-1]["event_ms"],evidence_refs=[r["event_id"] for r in rows],
                available_ms=max(r["available_ms"] for r in rows))

class View:
    """Visible versioned raw events at an availability cut. No latest-valid fallback
    behind a conflicting/newer incomplete sample. Shared canonical stream index."""
    def __init__(self,observations,as_of):
        self.as_of=as_of;groups={};self.streams={};self.conflicts=set()
        for o in observations:
            if o["available_ms"]<=as_of and o["event_ms"]<=as_of:
                grp=groups.setdefault(o["natural_key"],{})
                # Repeated normalized identical payload keeps earliest availability.
                prior=grp.get(o["event_id"])
                if prior is None or o["available_ms"]<prior["available_ms"]:grp[o["event_id"]]=o
        for key,versions in groups.items():
            o=min(versions.values(),key=lambda x:(x["available_ms"],x["event_id"]))
            if o["data_kind"]=="specialist.fact":
                # A failed attempt is not a contradictory number. Later complete
                # evidence may recover it; differing qualified numbers never silently win.
                ordered=sorted(versions.values(),key=lambda x:(x["available_ms"],x["event_id"]))
                o=ordered[-1]
                qualified={x["values"]["value"] for x in ordered if x["values"]["status"]=="qualified_mock"}
                if len(qualified)>1 or sum(x["available_ms"]==o["available_ms"] for x in ordered)>1:self.conflicts.add(key)
            elif len(versions)>1:self.conflicts.add(key)
            self.streams.setdefault((o["symbol"],o["data_kind"],o["lane"]),[]).append(o)
        for seq in self.streams.values():seq.sort(key=lambda z:z["event_ms"])
        self._times={k:[o['event_ms'] for o in seq] for k,seq in self.streams.items()}
        self._cache={}
    def rows(self,sy,kind,lane,t):
        key=(sy,kind,lane);return self.streams.get(key,[])[:bisect_right(self._times.get(key,[]),t)]
    def good(self,o):return o["quality"]=="qualified" and o["natural_key"] not in self.conflicts
    def latest(self,sy,kind,lane,t,age):
        rows=self.rows(sy,kind,lane,t)
        if not rows:return None
        o=rows[-1]
        if not self.good(o) or t-o["event_ms"]>age:return None
        if lane and o["event_ms"]!=due(t,LANES[lane]):return None
        return o
    def contiguous(self,sy,kind,lane,t,age,n):
        latest=self.latest(sy,kind,lane,t,age)
        if latest is None:return []
        if n<=0 or n>10080:return []
        rows=self.rows(sy,kind,lane,t)[-n:];step=LANES[lane]
        if len(rows)!=n or not all(self.good(o) for o in rows) or any(b["event_ms"]-a["event_ms"]!=step for a,b in zip(rows,rows[1:])):return []
        return rows
    def coverage(self,sy,lane,cutoff,t):
        step=LANES[lane];first=(cutoff//step)*step+step-1
        if first<=cutoff:first+=step
        last=due(t,step);rows=self.rows(sy,"bar",lane,t)
        if last<first:
            # No due bar since cutoff. Verify prior close exists; otherwise unknown.
            expected=due(cutoff,step)
            return dict(complete=any(o["event_ms"]==expected and self.good(o) for o in rows),
                        verified_through_ms=cutoff if any(o["event_ms"]==expected and self.good(o) for o in rows) else None,
                        last_checked_ms=t,first_missing_ms=None if any(o["event_ms"]==expected and self.good(o) for o in rows) else expected)
        good={o["event_ms"] for o in rows if self.good(o)}
        cur=first;verified=cutoff
        # Technical resource cap: no skipping intervals to manufacture coverage.
        if (last-first)//step>100_000:return dict(complete=False,verified_through_ms=None,last_checked_ms=t,first_missing_ms=first)
        while cur<=last and cur in good:verified=cur;cur+=step
        return dict(complete=cur>last,verified_through_ms=verified,last_checked_ms=t,first_missing_ms=None if cur>last else cur)
    def metric(self,m,t):
        key=(metric_key(m),m["max_age_ms"],t)
        if key not in self._cache:
            try:
                result=self._metric(m,t)
                if result is not None:
                    cap=m["capability"]
                    result.update(capability=cap,unit=CATALOG[cap]["unit"],capability_version=VERSION,
                        provenance="basis_synthetic_fixture" if cap.startswith("basis.") else "offline_bar_approximation" if cap.startswith("math.bar_vp_") or cap=="bar.taker_delta" else "offline_deterministic_derived" if cap.startswith("math.") or cap=="snapshot.depth_impact_bps" else "offline_fixture_observation",
                        parameters=m["params"])
                    if cap.startswith("math.bar_vp_") or cap=="bar.taker_delta":result["tick_reconciled"]=False
                    if cap=="snapshot.depth_impact_bps":result["includes_spread"]=True
                self._cache[key]=result
            except (ValueError,ArithmeticError,KeyError,TypeError,OverflowError):self._cache[key]=None
        return self._cache[key]
    def _metric(self,m,t):
        cap=m["capability"];sy=m["symbol"];lane=m["lane"];p=m["params"];age=m["max_age_ms"]
        if cap.startswith("basis."):
            d=basis.demand(m,t)
            if d is None:return None
            rows=[o for o in self.rows(sy,"specialist.fact",None,t) if o["values"]["capability"]==cap and o["values"]["params"]==p and (o["values"]["window_start_ms"],o["values"]["window_end_ms"])==(d["window_start_ms"],d["window_end_ms"])]
            if not rows:return None
            o=rows[-1]
            if not self.good(o) or t-o["event_ms"]>age or o["values"]["status"]!="qualified_mock":return None
            return metric_value(o["values"]["value"],[o])
        if cap.startswith("bar."):
            o=self.latest(sy,"bar",lane,t,age)
            if not o:return None
            v=o["values"];name=cap[4:]
            if name in {"open","high","low","close","quote_volume","base_volume","trade_count"}:
                x=v[{"open":"o","high":"h","low":"l","close":"c","quote_volume":"q","base_volume":"v","trade_count":"n"}[name]]
                return metric_value(x,[o])
            total,buy=(("q","tq") if p["basis"]=="quote" else ("v","tb"))
            if v[total] is None or v[buy] is None:return None
            a,b=Decimal(v[total]),Decimal(v[buy])
            return metric_value((b/a if a else None) if name=="taker_buy_share" else 2*b-a,[o])
        if cap in ("live.bid","live.ask","live.spread_bps"):
            o=self.latest(sy,"live.quote",None,t,age)
            if not o:return None
            a=Decimal(o["values"]["ask"]);b=Decimal(o["values"]["bid"])
            return metric_value(a if cap=="live.ask" else b if cap=="live.bid" else 10000*(a-b)/((a+b)/2),[o])
        if cap=="snapshot.depth_impact_bps":
            o=self.latest(sy,"snapshot.depth",None,t,age)
            if not o:return None
            v=o["values"];mid=(Decimal(v["bids"][0][0])+Decimal(v["asks"][0][0]))/2
            remain=Decimal(p["notional_quote"]);qty=Decimal(0);spent=Decimal(0)
            for px,q in v["asks" if p["side"]=="buy" else "bids"][:p["depth_limit"]]:
                px,q=Decimal(px),Decimal(q);turn=min(remain,px*q)
                qty+=turn/px;spent+=turn;remain-=turn
                if remain==0:break
            if remain>0 or qty<=0:return None
            avg=spent/qty;impact=10000*(avg-mid)/mid if p["side"]=="buy" else 10000*(mid-avg)/mid
            return metric_value(impact,[o])
        if cap=="math.oi_change_fraction":
            rs=self.contiguous(sy,"oi_period",lane,t,age,p["length"]+1)
            if not rs:return None
            a,b=Decimal(rs[0]["values"]["value"]),Decimal(rs[-1]["values"]["value"])
            return metric_value((b-a)/a if a else None,rs)
        if cap.startswith(("live.","snapshot.")):
            o=self.latest(sy,cap,None,t,age)
            result=metric_value(o["values"]["value"],[o]) if o else None
            if result is not None and cap=="snapshot.funding_rate":result["rate_kind"]=o["values"]["rate_kind"]
            return result
        if cap.startswith("math."):
            n=p.get("length")
            if cap=="math.vwap" and p["anchor"]!="rolling":
                anchor=am.utc_session_anchor_ms(t,p["anchor"])
                count=(due(t,LANES[lane])+1-anchor)//LANES[lane]
                if count<1:return None
            else:count=n+(2 if cap=="math.range_atr_ratio" else 1 if cap in ("math.atr","math.signed_efficiency","math.quote_volume_ratio") else 0)
            rs=self.contiguous(sy,"bar",lane,t,age,count)
            if not rs:return None
            if cap=="math.quote_volume_ratio":
                vs=[r["values"]["q"] for r in rs]
                if any(v is None for v in vs):return None
                vs=list(map(Decimal,vs));base=(statistics.median(vs[:-1]) if p["baseline"]=="median" else statistics.mean(vs[:-1]))
                return metric_value(vs[-1]/base if base else None,rs)
            # Existing canonical math, pinned finite seed/window; no divergent ATR formula.
            rr=[]
            for r in rs:
                v=r["values"];k={"t":r["event_ms"]-LANES[lane]+1,"ct":r["event_ms"]}
                for f in ("o","h","l","c","v","q","tb","tq"):
                    if v[f] is not None:k["qv" if f=="q" else f]=float(v[f])
                if v["n"] is not None:k["tc"]=v["n"]
                rr.append(k)
            if cap in ("math.atr","math.range_atr_ratio"):
                seg=rr[:-1] if cap=="math.range_atr_ratio" else rr
                res=cm.wilder_atr(seg,n,cutoff_ms=seg[-1]["ct"]);a=res.get("atr") if res.get("status")=="ok" else None
                return metric_value((rr[-1]["h"]-rr[-1]["l"])/a if cap=="math.range_atr_ratio" and a else a if cap=="math.atr" else None,rs)
            if cap=="math.signed_efficiency":
                res=cm.signed_efficiency(rr,n,cutoff_ms=rr[-1]["ct"])
                return metric_value(res.get("signed_efficiency") if res.get("status")=="ok" else None,rs)
            if cap.startswith("math.bar_vp_"):
                if any(r["values"]["q"] is None for r in rs):return None
                res=am.approximate_volume_profile(rr,bins=p["bins"],value_area_pct=float(p["value_area_fraction"]),cutoff_ms=t,use_quote_volume=True)
                return metric_value(res.get(cap.rsplit("_",1)[1]) if res.get("status")=="bar_approximated" and res.get("coverage_status")=="complete" and res.get("tick_reconciled") is False else None,rs)
            if cap=="math.vwap":
                if any(r["values"]["q"] is None or r["values"]["v"] is None for r in rs):return None
                if p["anchor"]=="rolling":
                    a=sum(Decimal(r["values"]["q"]) for r in rs);b=sum(Decimal(r["values"]["v"]) for r in rs)
                    return metric_value(a/b if b else None,rs)
                if rr[0]["t"]!=anchor:return None
                res=am.anchored_session_vwap(rr,anchor_kind=p["anchor"],cutoff_ms=t)
                return metric_value(res.get("vwap") if res.get("status")=="ok" else None,rs)
        return None
    def cross(self,m,t,direction,level):
        cur=self.metric(m,t)
        if not cur:return None
        cap=m["capability"];lane=m["lane"]
        # Only regularly sampled closed data have a provable predecessor in WP1.
        # No continuous live cross claim from two unrelated snapshots.
        if lane is None:return None
        prev=self.metric(m,cur["event_ms"]-LANES[lane])
        if prev is None or prev["event_ms"]!=cur["event_ms"]-LANES[lane]:return None
        a,b=Decimal(prev["value"]),Decimal(cur["value"]);x=Decimal(level)
        return a<=x<b if direction=="above" else a>=x>b

TEMPORAL_MODES=frozenset({"historical_qualification","initial_assessment","forward_transition"})

def classify_bar_evidence(event_ms,available_ms,evaluation_ms,*,activation_ms=None,is_closed=True,lane_step_ms=None,max_age_ms=None,clock_skew_tolerance_ms=0,temporal_mode="forward_transition"):
    """Classify a bar observation's temporal eligibility for a given evaluation role.

    Separates:
      - historical_qualification: pre-plan closed bars are valid structure evidence.
      - initial_assessment: explicit initial check of plan state at activation.
      - forward_transition: only strictly post-activation closed bars (event_ms > activation_ms)
        may trigger forward state transitions such as INVALIDATED.
    """
    if temporal_mode not in TEMPORAL_MODES:
        raise ValueError(f"invalid temporal_mode: {temporal_mode!r}")
    if is_closed is not True:
        return {"eligible":False,"status":"incomplete_bar","event_ms":event_ms,"available_ms":available_ms,"evaluation_ms":evaluation_ms}
    if type(event_ms) is not int or type(available_ms) is not int or type(evaluation_ms) is not int:
        return {"eligible":False,"status":"invalid_timestamp","event_ms":event_ms,"available_ms":available_ms,"evaluation_ms":evaluation_ms}
    tol=max(0,int(clock_skew_tolerance_ms or 0))
    if lane_step_ms is not None and event_ms>evaluation_ms+tol and event_ms>due(evaluation_ms+tol,int(lane_step_ms)):
        return {"eligible":False,"status":"incomplete_bar","event_ms":event_ms,"available_ms":available_ms,"evaluation_ms":evaluation_ms}
    if available_ms<event_ms:
        return {"eligible":False,"status":"availability_before_event","event_ms":event_ms,"available_ms":available_ms,"evaluation_ms":evaluation_ms}
    if event_ms>evaluation_ms+tol or available_ms>evaluation_ms+tol:
        return {"eligible":False,"status":"clock_skew_future","event_ms":event_ms,"available_ms":available_ms,"evaluation_ms":evaluation_ms}
    if temporal_mode=="forward_transition" and activation_ms is not None and (event_ms<int(activation_ms) or (event_ms==int(activation_ms) and available_ms<=int(activation_ms))):
        return {"eligible":False,"status":"pre_activation","event_ms":event_ms,"available_ms":available_ms,"evaluation_ms":evaluation_ms,"activation_ms":int(activation_ms)}
    if max_age_ms is not None and evaluation_ms-event_ms>int(max_age_ms):
        return {"eligible":False,"status":"stale_bar","event_ms":event_ms,"available_ms":available_ms,"evaluation_ms":evaluation_ms,"max_age_ms":int(max_age_ms)}
    return {"eligible":True,"status":"eligible","event_ms":event_ms,"available_ms":available_ms,"evaluation_ms":evaluation_ms}

def eval_expr(n,metrics,view,t,source_results=None,*,trace=None,temporal_mode=None,activation_ms=None,require_closed=True,max_bar_age_ms=None,clock_skew_tolerance_ms=0):
    if temporal_mode is not None and temporal_mode not in TEMPORAL_MODES:
        raise ValueError(f"invalid temporal_mode: {temporal_mode!r}")
    if n is None:return None
    k=n["kind"]
    kw=dict(trace=trace,temporal_mode=temporal_mode,activation_ms=activation_ms,require_closed=require_closed,max_bar_age_ms=max_bar_age_ms,clock_skew_tolerance_ms=clock_skew_tolerance_ms)
    if k=="all":return tri_all(eval_expr(c,metrics,view,t,source_results,**kw) for c in n["children"])
    if k=="any":return tri_any(eval_expr(c,metrics,view,t,source_results,**kw) for c in n["children"])
    if k=="not":return tri_not(eval_expr(n["child"],metrics,view,t,source_results,**kw))
    if k=="after":return t>=n["at_ms"]
    if k=="source_condition":return (source_results or {}).get(n["group"])
    m=metrics[n["metric"]]
    if k=="cross":return view.cross(m,t,n["direction"],n["level"])
    if k=="consecutive_bars":
        cnt=int(n["count"]);lane=m.get("lane")
        if hasattr(view,"consecutive_bars"):
            return view.consecutive_bars(m,t,n["op"],n["value"],cnt)
        if lane is None or cnt<2 or lane not in LANES:return None
        step=LANES[lane]
        cur=view.metric(m,t)
        if cur is None:return None
        vals=[cur]
        ev_ms=cur["event_ms"]
        for i in range(1,cnt):
            prev=view.metric(m,ev_ms-i*step)
            if prev is None or prev["event_ms"]!=ev_ms-i*step:return None
            vals.append(prev)
        op_fn=OPS[n["op"]];target=Decimal(n["value"])
        return all(op_fn(Decimal(item["value"]),target) for item in vals)
    v=view.metric(m,t)
    if v is None:return None
    if temporal_mode is not None and m.get('capability','').startswith(('bar.','math.')):
        lane=m.get('lane')
        ev_ms=v.get('event_ms')
        av_ms=v.get('available_ms',ev_ms)
        is_closed=(v.get('is_closed',True) is not False) if require_closed else True
        tchk=classify_bar_evidence(
            ev_ms,av_ms,t,
            activation_ms=activation_ms,
            is_closed=is_closed,
            lane_step_ms=LANES.get(lane) if (require_closed and lane in LANES) else None,
            max_age_ms=max_bar_age_ms,
            clock_skew_tolerance_ms=clock_skew_tolerance_ms,
            temporal_mode=temporal_mode,
        )
        if not tchk['eligible']:
            if trace is not None and m['capability']=='bar.close':
                trace.append({
                    'source':'closed_bar','symbol':m['symbol'],'lane':lane,
                    'condition':json.dumps(n,separators=(',',':')),'result':None,
                    'close':v['value'],'close_ms':ev_ms,'available_ms':av_ms,
                    'temporal_mode':temporal_mode,'temporal_status':tchk['status'],'eligible':False,
                })
            return None
    x=Decimal(v["value"])
    if k=="cmp":
        result = OPS[n["op"]](x, Decimal(n["value"]))
    elif k=="between":
        result = ((x >= Decimal(n["low"]) if n["inclusive_low"] else x > Decimal(n["low"]))
                  and (x <= Decimal(n["high"]) if n["inclusive_high"] else x < Decimal(n["high"])))
    else:
        raise ValueError("invalid expression")
    if trace is not None and m['capability'] == 'bar.close':
        entry = {
            'source': 'closed_bar', 'symbol': m['symbol'], 'lane': m['lane'],
            'condition': json.dumps(n, separators=(',', ':')), 'result': result,
            'close': v['value'], 'close_ms': v['event_ms'], 'available_ms': v.get('available_ms'),
        }
        if temporal_mode is not None:
            entry['temporal_mode'] = temporal_mode
            entry['temporal_status'] = 'eligible'
            entry['eligible'] = True
        trace.append(entry)
    return result

def eval_invalidation_expr(expr,metrics,view,t,*,activation_ms=None,initial_assessment=False,trace=None,clock_skew_tolerance_ms=0,max_bar_age_ms=None):
    """Evaluate an invalidation expression with explicit temporal semantics."""
    mode="initial_assessment" if initial_assessment else ("forward_transition" if activation_ms is not None else "historical_qualification")
    return eval_expr(expr,metrics,view,t,trace=trace,temporal_mode=mode,activation_ms=activation_ms,require_closed=True,max_bar_age_ms=max_bar_age_ms,clock_skew_tolerance_ms=clock_skew_tolerance_ms)

def _source(n,view,t,cutoff,confirmations,*,potential=False,post_cutoff=True):
    k=n["kind"]
    if k in ("all","any"):
        fn=tri_all if k=="all" else tri_any
        return fn(_source(c,view,t,cutoff,confirmations,potential=potential,post_cutoff=post_cutoff) for c in n["conditions"])
    if k=="clock_at_or_after":return t>=n["at_ms"]
    if k in ("qualitative","event_confirmed"):
        if potential:return True
        r=confirmations.get(n["id"])
        if r and r["observed_ms"]<=t<=r["valid_until_ms"] and r["available_ms"]<=view.as_of:return r["value"]
        return None
    if n["observation_type"]!="closed_bar":return None
    o=view.latest(n["symbol"],"bar",n["lane"],t,n["max_age_ms"])
    if not o or post_cutoff and o["event_ms"]<=cutoff:return None
    return OPS[n["op"]](Decimal(o["values"]["c"]),Decimal(str(n["level"])))

def source_results(packet,view,t,confirmations):
    cutoff=packet["source"]["source_cutoff_ms"];results={}
    for k in ("wake","readiness","expiry"):
        nodes=source_nodes(packet,k)
        if k=="readiness":results[k]=tri_all(_source(n,view,t,cutoff,confirmations) for n in nodes) if nodes else None
        else:results[k]=tri_any(_source(n,view,t,cutoff,confirmations) for n in nodes) if nodes else (False if k=="expiry" else None)
    results["readiness_potential"]=tri_all(_source(n,view,t,cutoff,confirmations,potential=True) for n in source_nodes(packet,"readiness")) if source_nodes(packet,"readiness") else None
    return results

def invalidation_path(packet,view,t):
    cutoff=packet["source"]["source_cutoff_ms"];nodes=source_nodes(packet,"invalidation");coverage={}
    if not nodes:return None,None,coverage
    times={t};uncertain=False
    for n in nodes:
        for leaf in leaves(n):
            if leaf["kind"]=="price" and leaf["observation_type"]=="closed_bar":
                sy,la=leaf["symbol"],leaf["lane"];c=view.coverage(sy,la,cutoff,t);coverage[sy+":"+la]=c
                uncertain |= not c["complete"]
                times.update(o["event_ms"] for o in view.rows(sy,"bar",la,t) if cutoff<o["event_ms"])
            elif leaf["kind"] in ("qualitative","event_confirmed") or leaf["kind"]=="price":uncertain=True
    def proof(n,ck):
        """True requires a post-cutoff witness on its actual true branch."""
        if n["kind"] in ("all","any"):
            children=[proof(c,ck) for c in n["conditions"]]
            if n["kind"]=="all":
                val=tri_all(x[0] for x in children)
                refs=[r for v,rs in children for r in rs] if val is True else []
            else:
                val=tri_any(x[0] for x in children)
                refs=[r for v,rs in children if v is True for r in rs]
            return val,refs
        val=_source(n,view,ck,cutoff,{},post_cutoff=False)
        refs=[]
        if val is True and n["kind"]=="price" and n["observation_type"]=="closed_bar":
            o=view.latest(n["symbol"],"bar",n["lane"],ck,n["max_age_ms"])
            if o and o["event_ms"]>cutoff:refs=[o["event_id"]]
        return val,refs
    for ck in sorted(times):
        vals=[proof(n,ck) for n in nodes]
        matched={r for v,refs in vals if v is True for r in refs}
        if matched:return True,dict(occurred_ms=ck,evidence_refs=sorted(matched)),coverage
        if any(v is None or v is True for v,_ in vals):uncertain=True
    return (None if uncertain else False),None,coverage

def initial_state(plan,receipt,imported_ms):
    return dict(checkpoint_version=1,phase="waiting",health=["authority_blocked"],profile="sentinel",profile_since_ms=imported_ms,
        episode=1,activation_ms=max(imported_ms,plan["timing"]["not_before_ms"] if plan["timing"] else imported_ms),
        last_evaluated_ms=imported_ms,first_invalidation=None,expired_at_ms=None,terminal_reason=None,terminal_at_ms=None,paused=False,
        sequence=None,coverage={},wake_latched=False,wake_count=0,last_wake_ms=None,dependency_latches={},last_gate=None,
        candidate_serial=0,active_diagnostic_event_id=None,diagnostic_emitted=False,diagnostic_acknowledged=False,gate_started_ms=None,region_seen=False,judgment_attempts=0,judgment_episode=None,judgment_started_ms=None,judgment_request=None,confirmations={},fetch_budget={},last_results={},
        plan_digest=receipt["plan_digest"])

def _seq(plan,state,metrics,view,now):
    spec=plan["rules"]["sequence"]
    if spec is None:return True,None
    stages=spec["stages"];start=state["activation_ms"];idx=0;streak=0;last=None;completed=[];resets=0;reset_latch=False;exhausted=False
    # Reconstruct bounded chronological progress from causal event history. Late
    # observations may recover context but do not issue historical candidates.
    streams={}
    for stage in stages:
        for mid in expr_refs(stage["when"]):
            m=metrics[mid];streams[raw_stream(m)]=True
    if spec["reset_if"]:
        for mid in expr_refs(spec["reset_if"]):
            m=metrics[mid];streams[raw_stream(m)]=True
    times={}
    for (sy,kind,lane),rows in view.streams.items():
        if not any(k[:3]==(sy,kind,lane) for k in streams):continue
        for o in rows:
            if observation_stream(o) not in streams:continue
            if start<o["event_ms"]<=now:
                times.setdefault(o["event_ms"],[]).append(o)
    def reset(at):
        nonlocal idx,start,streak,last,completed,resets,exhausted
        if resets>=spec["max_resets"]:exhausted=True;return
        resets+=1;idx=0;start=at;streak=0;last=None;completed=[]
    def deadline_until(t):
        nonlocal exhausted
        while not exhausted:
            deadline=(start if idx==0 else completed[-1]["event_ms"])+(stages[idx]["max_wait_ms"] if idx<len(stages) else min(spec["completion_ttl_ms"],plan["timing"]["max_gate_age_ms"]))
            # plan expiry wins; inclusive deadline.
            if t<=deadline:return
            reset(deadline)
    for t,es in sorted(times.items()):
        deadline_until(t)
        if exhausted:break
        rc=eval_expr(spec["reset_if"],metrics,view,t)
        if spec["reset_if"] is not None:
            if rc is True and not reset_latch:reset(t);reset_latch=True;continue
            if rc is False:reset_latch=False
            if rc is None or rc is True:continue
        if idx>=len(stages):continue
        st=stages[idx]; refs=expr_refs(st["when"]);relevant=[]
        for mid in refs:
            m=metrics[mid];v=view.metric(m,t)
            if v and v["event_ms"]==t and (st["lane"] is None or m["lane"]==st["lane"]):
                relevant.extend(v["evidence_refs"])
        # If relevant lane has an actual but unusable bar, break streak.
        matching=any(e["lane"]==st["lane"] and any(metrics[mid]["symbol"]==e["symbol"] and metrics[mid]["lane"]==e["lane"] for mid in refs) for e in es)
        if not relevant:
            if matching:streak=0;last=None
            continue
        if t<=(start if idx==0 else completed[-1]["event_ms"]):continue
        if st["lane"] and last is not None and t-last!=LANES[st["lane"]]:streak=0
        verdict=eval_expr(st["when"],metrics,view,t)
        streak=streak+1 if verdict is True else 0;last=t
        if streak>=st["min_distinct_bars"]:
            completed.append(dict(id=st["id"],event_ms=t,evidence_refs=sorted(set(relevant))))
            idx+=1;streak=0;last=None
    deadline_until(now)
    info=dict(stage_index=idx,streak=streak,last_distinct_ms=last,completed=completed,resets=resets,exhausted=exhausted,epoch_start_ms=start)
    return idx==len(stages) and not exhausted,info

def _wake_request(plan,state,packet,now,trigger_ms,why,refs,*,dependency_id=None,cause=None):
    w=plan["wake"] or dict(scope="targeted",symbols=[plan["instrument"]["symbol"]],lanes=plan["instrument"]["monitoring_lanes"],
        question="Reassess original C04 source wake or changed dependency: "+packet["dossier"]["opportunity_id"],reason=why,
        merge_key="target:"+plan["instrument"]["symbol"],urgency="normal",cooldown_ms=900000,request_ttl_ms=900000,rearm="after_false")
    rid=digest([plan["plan_id"],plan["plan_revision"],"wake",state["wake_count"],dependency_id])
    return dict(schema="openbot-c05-research-request-v1",request_id=rid,origin_event_ids=[],origin_plan_refs=[{"plan_id":plan["plan_id"],"revision":plan["plan_revision"],"episode":state["episode"]}],
        created_ms=now,triggering_event_ms=trigger_ms,available_ms=now,expires_ms=min(now+w["request_ttl_ms"],plan["timing"]["expiry_ms"] if now<plan["timing"]["expiry_ms"] else now+w["request_ttl_ms"]),
        scope=w["scope"],symbols=w["symbols"],lanes=w["lanes"],questions=[w["question"]],reason=w["reason"],evidence_refs=refs,
        current_source_refs=[plan["source"]],cause_digest=digest(cause if cause is not None else [why,plan["instrument"]["symbol"]]),merge_key=w["merge_key"],urgency=w["urgency"],policy_id=VERSION,mode=MODE)

def _intent(plan,state,packet,receipt,now,results,quote,refs,view,metrics):
    tr=plan["trade"];s=packet["scenario"];ep=tr["entry_policy"]
    expiry=min(plan["timing"]["expiry_ms"],now+plan["timing"]["intent_ttl_ms"],quote["event_ms"]+next(m["max_age_ms"] for m in plan["metrics"] if m["capability"]==("live.ask" if plan["instrument"]["direction"]=="long" else "live.bid") and m["symbol"]==plan["instrument"]["symbol"]))
    caps=[expiry,state["gate_started_ms"]+plan["timing"]["max_gate_age_ms"]]
    caps.extend(c["valid_until_ms"] for c in state["confirmations"].values() if c["episode"]==state["episode"])
    if state["sequence"] and state["sequence"]["completed"]:
        caps.append(state["sequence"]["completed"][-1]["event_ms"]+plan["rules"]["sequence"]["completion_ttl_ms"])
    for m in metrics.values():
        if m["required"] or any(m["id"]==r["metric_id"] and r["required"] for r in receipt["effective_data_requirements"]):
            v=view.metric(m,now)
            if v:
                caps.append(v["event_ms"]+m["max_age_ms"])
                if m["lane"]:caps.append(v["event_ms"]+LANES[m["lane"]])
    for n in source_nodes(packet,"readiness")+source_nodes(packet,"invalidation")+source_nodes(packet,"expiry"):
        for lf in leaves(n):
            if lf["kind"]=="price" and lf["observation_type"]=="closed_bar":
                v=view.latest(lf["symbol"],"bar",lf["lane"],now,lf["max_age_ms"])
                if v:caps.extend([v["event_ms"]+lf["max_age_ms"],v["event_ms"]+LANES[lf["lane"]]])
    expiry=min(caps)
    if expiry<=now:return None
    return dict(schema="openbot-c05-intent-v1",event_id=digest({"plan_id":plan["plan_id"],"plan_revision":plan["plan_revision"],"episode_id":state["episode"],"candidate_serial":state["candidate_serial"],"kind":"diagnostic_gate_met"}),
        kind="diagnostic_gate_met",plan_id=plan["plan_id"],plan_revision=plan["plan_revision"],plan_digest=receipt["plan_digest"],episode_id=state["episode"],candidate_serial=state["candidate_serial"],
        source=plan["source"],current_state_revision=None,authority_receipt_sha256=None,scenario_status="offline_diagnostic_only",
        observed_ms=quote["event_ms"],evaluated_ms=now,issued_ms=now,valid_until_ms=max(now,expiry),evidence_refs=refs,
        mandatory_condition_results=results,gate_coverage=state["coverage"],side_quote=quote,allowed_region=[ep["region_low"],ep["region_high"]],
        analytical_invalidation=s["invalidation"],protection_reference=tr["protection"],obstacle_policy_sha256=digest(tr["management"]),
        economics={"status":"unknown_unqualified","configured_assumptions":tr["economics"]},pending_obligations=receipt["pending_obligations"],
        conflict_group=plan["instrument"]["conflict_group"],supersedes_event_id=None,mode=MODE,production_routable=False,execution_authorized=False)

def required_metrics(receipt,profile,final=False):
    order= {"sentinel":0,"normal":1,"hot":2,"final":3}
    return [r for r in receipt["effective_data_requirements"] if order[r["profile"]]<=order[profile] or final and r["profile"]=="final"]

def raw_stream(r):
    cap=r["capability"];lane=r["lane"]
    if cap.startswith("basis."):return (r["symbol"],"specialist.fact",None,cap,digest(r["params"]))
    if CATALOG[cap]["kind"]=="bar":kind="bar"
    elif cap=="math.oi_change_fraction":kind="oi_period"
    elif cap in ("live.ask","live.bid","live.spread_bps"):kind="live.quote"
    elif cap=="snapshot.depth_impact_bps":kind="snapshot.depth"
    else:kind=cap
    return (r["symbol"],kind,lane)

def observation_stream(o):
    v=o["values"]
    return (o["symbol"],o["data_kind"],o["lane"],v["capability"],digest(v["params"])) if o["data_kind"]=="specialist.fact" else (o["symbol"],o["data_kind"],o["lane"])

def shared_requirements(entries):
    """Dedup raw streams, not scenario semantics or volume derivation parameters."""
    out={}
    for r in entries:
        key=raw_stream(r);lane=r["lane"]
        d=out.setdefault(key,dict(symbol=key[0],data_kind=key[1],lane=key[2],warmup=1,metric_keys=[]))
        if len(key)>3:d.update(provider="basis",capability=r["capability"],params=r["params"])
        d["metric_keys"]=sorted(set(d["metric_keys"]+[r["key"]]))
        w=r["warmup"]
        if isinstance(w,str):
            step=LANES[lane];w=(7 if w=="weekly_utc" else 1)*86400000//step+1
        d["warmup"]=max(d["warmup"],w)
    return [out[k] for k in sorted(out,key=lambda k:tuple(str(x) for x in k))]

def _new_decision_bar(plan,packet,view,now,since):
    """Only an actually available, qualified close strictly after the prior
    window/dispatch can refresh it. Do not count quote noise, unrelated staged
    feeds, repeated deliveries, or a backfill of an older candle as a new bar.
    No additional data acquisition is implied here."""
    if since is None:return False
    lanes={(lf["symbol"],lf["lane"],lf["max_age_ms"]) for root in source_nodes(packet,"readiness")
           for lf in leaves(root) if lf["kind"]=="price" and lf["observation_type"]=="closed_bar"}
    lane=packet["dossier"].get("horizon_profile",{}).get("execution_lane")
    if lane in LANES:lanes.add((plan["instrument"]["symbol"],lane,LANES[lane]))
    return any(o and o["event_ms"]>since for sy,la,age in lanes
               for o in [view.latest(sy,"bar",la,now,age)])

def reduce(plan,packet,receipt,prior,observations,now,*,shared_view=None,_static_verified=False):
    """One deterministic reducer step; store commits proposals with checkpoint."""
    if type(now) is not int or now<prior["last_evaluated_ms"]:raise ValueError("nonmonotonic evaluation clock")
    if receipt["mode"]!=MODE or (not _static_verified and (receipt["plan_digest"]!=digest(plan) or receipt["source_binding_digest"]!=digest(packet))):raise ValueError("offline plan/source receipt mismatch")
    state=copy.deepcopy(prior);state["last_evaluated_ms"]=now;evs=[];requests=[]
    if plan["disposition"]=="deferred":state["phase"]="terminal";state["terminal_reason"]="deferred";return state,evs,requests
    view=shared_view if shared_view is not None and shared_view.as_of==now else View(observations,now);metrics={m["id"]:m for m in plan["metrics"]};cutoff=packet["source"]["source_cutoff_ms"]
    health={"authority_blocked"};confirmed={k:r for k,r in state["confirmations"].items() if r["episode"]==state["episode"]}
    results=source_results(packet,view,now,confirmed)
    path_end=min(now,plan["timing"]["expiry_ms"],state["terminal_at_ms"] if state["terminal_at_ms"] is not None else now)
    inv,latch,cov=invalidation_path(packet,view,path_end);state["coverage"]=cov
    if latch:
        current=state["first_invalidation"]
        if current is None or latch["occurred_ms"]<current["occurred_ms"]:
            state["first_invalidation"]={**latch,"detected_ms":now}
            evs.append(dict(kind="source_invalidation",event_id=digest([plan["plan_id"],plan["plan_revision"],"source_invalidation",latch["occurred_ms"]]),**state["first_invalidation"]))
    if state["first_invalidation"]:inv=True
    results["invalidation"]=inv
    if inv is None:health.add("gap")
    if now>=plan["timing"]["expiry_ms"] or results["expiry"] is True:
        if state["expired_at_ms"] is None:state["expired_at_ms"]=min(now,plan["timing"]["expiry_ms"])
    if state["first_invalidation"]:
        state["terminal_reason"]="invalidated";state["terminal_at_ms"]=state["first_invalidation"]["occurred_ms"]
    elif state["expired_at_ms"] is not None and not state["terminal_reason"]:
        state["terminal_reason"]="expired";state["terminal_at_ms"]=state["expired_at_ms"]
    # Scheduler: wake is independent of terminal entry. Do not endlessly wake
    # retired plans; allow the actual simultaneous invalidation event on this step.
    extra=eval_expr(plan["rules"]["wake"],metrics,view,now,results)
    wake=tri_any([results["wake"],extra]) if plan["rules"]["wake"] else results["wake"]
    can_wake=not prior["terminal_reason"] and now>=state["activation_ms"] and not state["paused"]
    if can_wake and wake is False:state["wake_latched"]=False
    cool=(plan["wake"] or {}).get("cooldown_ms",900000)
    once=(plan["wake"] or {}).get("rearm")=="once"
    if can_wake and wake is True and not state["wake_latched"] and not(once and state["wake_count"]) and (state["last_wake_ms"] is None or now-state["last_wake_ms"]>=cool):
        state["wake_count"]+=1;state["wake_latched"]=True;state["last_wake_ms"]=now
        refs=sorted({o["event_id"] for n in source_nodes(packet,"wake") for lf in leaves(n) if lf["kind"]=="price" and lf["observation_type"]=="closed_bar"
                     for o in [view.latest(lf["symbol"],"bar",lf["lane"],now,lf["max_age_ms"])] if o})
        trigger=max([o["event_ms"] for o in observations if o["event_id"] in refs],default=now)
        cause={"source":[n for n in source_nodes(packet,"wake") if _source(n,view,now,cutoff,confirmed) is True],
               "extra":plan["rules"]["wake"] if extra is True else None,
               "metrics":[metrics[mid] for mid in sorted(expr_refs(plan["rules"]["wake"]))] if extra is True else []}
        requests.append(_wake_request(plan,state,packet,now,trigger,"source wake",refs,cause=cause))
    if state["terminal_reason"]:
        state["phase"]="terminal";state["judgment_request"]=None;state["health"]=sorted(health);state["last_results"]=results;return state,evs,requests
    prof=plan["profile"];cur=state["profile"]
    hot=eval_expr(prof["hot_enter"],metrics,view,now)
    normal=eval_expr(prof["normal_when"],metrics,view,now) if prof["normal_when"] is not None else True
    if prof["lead_ms"] is not None:
        step=LANES[plan["instrument"]["structural_lane"]]
        if (now//step+1)*step-now<=prof["lead_ms"]:normal=True
    desired="normal" if normal is True else "sentinel"
    if hot is True:desired="hot"
    elif cur=="hot" and (now-state["profile_since_ms"]<prof["min_dwell_ms"] or eval_expr(prof["hot_exit"],metrics,view,now) is not True):desired="hot"
    if desired!=cur:state["profile"]=desired;state["profile_since_ms"]=now
    if state["paused"]:health.add("owner_paused")
    # Extra cancel only reversible block in WP1; never infer historical live path.
    cancel=eval_expr(plan["rules"]["extra_cancel"],metrics,view,now)
    results["extra_cancel"]=False if plan["rules"]["extra_cancel"] is None else cancel
    # Only an extra cancellation supported by exclusively closed measurements
    # with gap-free replay can become terminal. Live/uncertain guards pause.
    cancel_expr=plan["rules"]["extra_cancel"]
    if cancel_expr is not None:
        mids=expr_refs(cancel_expr)
        if mids and all(metrics[mid]["lane"] is not None and CATALOG[metrics[mid]["capability"]]["kind"]=="bar" for mid in mids):
            checks=[view.coverage(metrics[mid]["symbol"],metrics[mid]["lane"],state["activation_ms"],now) for mid in mids]
            if all(c["complete"] for c in checks):
                times=sorted({o["event_ms"] for mid in mids for o in view.rows(metrics[mid]["symbol"],"bar",metrics[mid]["lane"],now) if state["activation_ms"]<o["event_ms"]})
                for ct in times:
                    if eval_expr(cancel_expr,metrics,view,ct) is True:
                        state["terminal_reason"]="operational_cancel";state["terminal_at_ms"]=ct;state["phase"]="terminal"
                        state["health"]=sorted(health);state["last_results"]=results;return state,evs,requests

    deps=[]
    for d in plan["rules"]["dependencies"]:
        val=eval_expr(d["condition"],metrics,view,now)
        if d["role"]=="required":deps.append(val)
        if d["on_false"]=="request":
            if val is True:state["dependency_latches"][d["id"]]=False
            if can_wake and val is False and not state["dependency_latches"].get(d["id"]):
                state["dependency_latches"][d["id"]]=True;state["wake_count"]+=1
                refs=sorted({e for mid in expr_refs(d["condition"]) for v in [view.metric(metrics[mid],now)] if v for e in v["evidence_refs"]})
                requests.append(_wake_request(plan,state,packet,now,now,d["reason"],refs,dependency_id=d["id"],cause={"dependency":d["condition"],"metrics":[metrics[mid] for mid in sorted(expr_refs(d["condition"]))]}))
    results["dependencies"]=tri_all(deps)
    if results["dependencies"] is not True:health.add("dependency_paused")
    seq_ok,seqinfo=_seq(plan,state,metrics,view,now);state["sequence"]=seqinfo;results["sequence"]=seq_ok
    if seqinfo and seqinfo["exhausted"]:
        state["phase"]="terminal";state["terminal_reason"]="sequence_exhausted";state["terminal_at_ms"]=now;state["health"]=sorted(health);state["last_results"]=results;return state,evs,requests
    for k in ("preconditions","entry"):
        results[k]=True if plan["rules"][k] is None else eval_expr(plan["rules"][k],metrics,view,now)
    side="live.ask" if plan["instrument"]["direction"]=="long" else "live.bid"
    side_ids={m["id"] for m in metrics.values() if m["capability"]==side and m["symbol"]==plan["instrument"]["symbol"]}
    active={r["metric_id"] for r in required_metrics(receipt,state["profile"])}
    results["observations"]=True
    final_requirements=[]
    for r in receipt["effective_data_requirements"]:
        if r["metric_id"] is None or not r["required"]:continue
        m=metrics[r["metric_id"]]
        if r["profile"]=="final":final_requirements.append(m)
        elif m["id"] not in side_ids and (m["id"] not in active or view.metric(m,now) is None):
            results["observations"]=None
            if m["capability"].startswith("basis."):health.add("provider_blocked")
    if results["observations"] is None:health.add("warming_up")
    if plan["kind"]=="research_wake" or plan["disposition"]=="monitor_only":
        state["phase"]="waiting";state["health"]=sorted(health);state["last_results"]=results;return state,evs,requests
    quote=next((view.metric(m,now) for m in metrics.values() if m["id"] in side_ids and m["id"] in active),None)
    ep=plan["trade"]["entry_policy"]
    results["side_region"]=None if quote is None else Decimal(ep["region_low"])<=Decimal(quote["value"])<=Decimal(ep["region_high"])
    gate=tri_all([results["readiness_potential"],results["dependencies"],seq_ok,results["preconditions"],results["entry"],results["observations"],tri_not(inv),tri_not(results["extra_cancel"])])
    results["structural_gate"]=gate
    had_region=state["region_seen"]
    if gate is False:
        state["gate_started_ms"]=None;state["region_seen"]=False
        state["confirmations"]={};state["judgment_request"]=None
    if gate is True and state["last_gate"] is False:
        state["episode"]+=1;state["confirmations"]={};state["judgment_request"]=None
        results=source_results(packet,view,now,{})|{k:v for k,v in results.items() if k not in ("wake","readiness","expiry","readiness_potential")}
        confirmed={}
    if gate is not None:state["last_gate"]=gate
    if gate is True and results["side_region"] is True:
        state["region_seen"]=True
    if results["side_region"] is False and (had_region or state["region_seen"]) and ep["miss_policy"]=="cancel_missed_move":
        state["terminal_reason"]="missed_move";state["terminal_at_ms"]=now;state["phase"]="terminal";state["health"]=sorted(health);state["last_results"]=results
        return state,evs,requests
    if state["judgment_request"] and now>state["judgment_request"]["deadline_ms"]:
        state["judgment_request"]=None;health.add("judgment_unresolved")
    if state["paused"] or now<state["activation_ms"] or gate is not True or results["side_region"] is not True:
        # A dormant/unusable entry window must not permanently consume the
        # armed clock. Keep an outstanding judgment's original deadline.
        if state["judgment_request"] is None:state["gate_started_ms"]=None
        state["phase"]="awaiting_judgment" if state["judgment_request"] and gate is True and not state["paused"] else "waiting"
        if state["phase"]=="awaiting_judgment":health.add("judgment_pending")
        state["health"]=sorted(health);state["last_results"]=results;return state,evs,requests
    final_missing=[m["id"] for m in final_requirements if view.metric(m,now) is None]
    results["final_missing"]=final_missing
    results["final_gate"]=True if plan["rules"]["final_gate"] is None else eval_expr(plan["rules"]["final_gate"],metrics,view,now)
    eco=plan["trade"]["economics"]
    if eco["max_impact_bps"] is not None:
        matching=[m for m in final_requirements if m["capability"] in ("snapshot.depth_impact_bps","basis.book_impact_bps") and m["symbol"]==plan["instrument"]["symbol"] and m["params"]["side"]==("buy" if plan["instrument"]["direction"]=="long" else "sell") and m["params"]["notional_quote"]==eco["reference_notional_quote"]]
        results["final_gate"]=tri_all([results["final_gate"]]+[(None if v is None else Decimal(v["value"])<=Decimal(eco["max_impact_bps"])) for m in matching for v in [view.metric(m,now)]])
    if final_missing or results["final_gate"] is not True:
        # Waiting for final data/acceptable economics is not an armed window.
        # Existing in-flight work still retains its fixed request deadline.
        if state["judgment_request"] is None:state["gate_started_ms"]=None
        state["phase"]="evaluating";health.add("final_blocked")
        if final_missing:health.add("warming_up")
        if any(metrics[mid]["capability"].startswith("basis.") for mid in final_missing):health.add("provider_blocked")
        if any(state["fetch_budget"].get(mid,{}).get("exhausted") for mid in final_missing):health.add("budget_blocked")
        state["health"]=sorted(health);state["last_results"]=results;return state,evs,requests
    # Re-arm only on a genuinely fresh relevant closed bar or a newly usable
    # entry window. A completed negative/expired verdict is not a permanent
    # veto while the C04 thesis remains alive. A new bar never extends an
    # in-flight request, the original thesis expiry, or the total attempt cap.
    fresh_judgment_bar=_new_decision_bar(plan,packet,view,now,state["judgment_started_ms"])
    judgment_needed=results["readiness"] is not True or results["expiry"] is not False
    if (state["judgment_request"] is None and judgment_needed and not state["diagnostic_acknowledged"]
            and state["judgment_episode"]==state["episode"] and state["judgment_attempts"]<2
            and fresh_judgment_bar):
        state["episode"]+=1;state["confirmations"]={};confirmed={}
        state["gate_started_ms"]=None
        results=source_results(packet,view,now,{})|{k:v for k,v in results.items() if k not in ("wake","readiness","expiry","readiness_potential")}
    if state["judgment_request"] is None and state["gate_started_ms"] is not None and now-state["gate_started_ms"]>=plan["timing"]["max_gate_age_ms"]:
        if _new_decision_bar(plan,packet,view,now,state["gate_started_ms"]):state["gate_started_ms"]=None
        else:
            health.add("gate_expired");state["phase"]="waiting";state["last_results"]=results;state["health"]=sorted(health)
            return state,evs,requests
    if state["gate_started_ms"] is None:state["gate_started_ms"]=now
    state["phase"]="armed"
    missing=sorted({lf["id"] for group in ("readiness","expiry") for n in source_nodes(packet,group) for lf in leaves(n)
                    if lf["kind"] in ("qualitative","event_confirmed") and _source(lf,view,now,cutoff,confirmed) is None})
    if results["readiness"] is not True or results["expiry"] is not False:
        if (missing and state["judgment_episode"]!=state["episode"] and state["judgment_attempts"]<2
                and not state["diagnostic_acknowledged"] and (state["judgment_started_ms"] is None or fresh_judgment_bar)):
            state["judgment_attempts"]+=1;state["judgment_episode"]=state["episode"];state["judgment_started_ms"]=now
            deadline=min(state["gate_started_ms"]+plan["timing"]["max_gate_age_ms"],plan["timing"]["expiry_ms"])
            qr=dict(kind="judgment_requested",event_id=digest([plan["plan_id"],plan["plan_revision"],state["episode"],"judgment"]),plan_id=plan["plan_id"],plan_revision=plan["plan_revision"],episode=state["episode"],missing_ids=missing,created_ms=now,deadline_ms=deadline,source_binding_digest=receipt["source_binding_digest"],mode=MODE)
            qr["evidence_refs"]=sorted({e for mid in active|{m["id"] for m in final_requirements} if mid in metrics for v in [view.metric(metrics[mid],now)] if v for e in v["evidence_refs"]}|{o["event_id"] for sy,k,la in {raw_stream(r) for r in receipt["effective_data_requirements"] if CATALOG[r["capability"]]["kind"]=="bar"} if k=="bar" for o in [view.latest(sy,k,la,now,LANES[la])] if o})
            state["judgment_request"]=qr;evs.append(qr)
        if state["judgment_request"]:state["phase"]="awaiting_judgment";health.add("judgment_pending")
        else:state["phase"]="waiting";health.add("judgment_unresolved")
    elif not state["active_diagnostic_event_id"] and not state["diagnostic_acknowledged"] and quote["event_ms"]+next(m["max_age_ms"] for m in metrics.values() if m["id"] in side_ids)>now:
        refs=sorted({e for m in metrics.values() for v in [view.metric(m,now)] if v for e in v["evidence_refs"]}|{o["event_id"] for sy,k,la in {raw_stream(r) for r in receipt["effective_data_requirements"] if CATALOG[r["capability"]]["kind"]=="bar"} if k=="bar" for o in [view.latest(sy,k,la,now,LANES[la])] if o})
        state["candidate_serial"]+=1
        e=_intent(plan,state,packet,receipt,now,results,quote,refs,view,metrics)
        if e is not None:evs.append(e);state["active_diagnostic_event_id"]=e["event_id"];state["diagnostic_emitted"]=True;state["phase"]="handoff_pending"
    if results["readiness"] is True and results["expiry"] is False:
        if state["diagnostic_acknowledged"]:state["phase"]="handed_off"
        elif state["active_diagnostic_event_id"]:state["phase"]="handoff_pending"
    state["health"]=sorted(health);state["last_results"]=results
    return state,evs,requests

def mock_confirmation(state,request,verdicts,now):
    """Fixture-only completion. Store never accepts arbitrary booleans as live
    confirmation; WP2 must replace this with trusted host evidence/receipts."""
    s=copy.deepcopy(state)
    if type(now) is not int or s["last_results"].get("structural_gate") is not True or s["judgment_request"]!=request or s["terminal_reason"] or s["paused"] or request["episode"]!=s["episode"] or not request["created_ms"]<=now<=request["deadline_ms"] or request["mode"]!=MODE:raise ValueError("obsolete fixture judgment")
    if set(verdicts)!=set(request["missing_ids"]) or any(v is not None and type(v) is not bool for v in verdicts.values()):raise ValueError("exact fixture verdict ids")
    for k,v in verdicts.items():
        if v is not None:s["confirmations"][k]=dict(value=v,episode=s["episode"],observed_ms=now,available_ms=now,valid_until_ms=request["deadline_ms"])
    s["judgment_request"]=None
    return s

def resolve_management(rules,triggered_ids):
    """Future-executor rulebook collision simulation; never a position action.
    The evaluator assumes the caller supplied exact triggered region and expression
    ids; resolving real fills, protection and price basis is outside WP1."""
    triggered=[r for r in rules if r["id"] in triggered_ids]
    if not triggered:return {"status":"none","selected":None}
    rank={"PROTECT_REQUEST":0,"REDUCE_REQUEST":1,"EXIT_REQUEST":1,"REVIEW":2,"HOLD":3}
    # Only one advisory selection per overlapping reference/region. Incompatible
    # equal precedence/priority => review, not summed reductions.
    triggered.sort(key=lambda r:(rank[r["action"]],r["priority"],r["id"]))
    first=triggered[0]
    ties=[r for r in triggered if rank[r["action"]]==rank[first["action"]] and r["priority"]==first["priority"]]
    semantics={(r["action"],r["quantity_fraction"],r["quantity_basis"],digest(r["protection_reference"])) for r in ties}
    if len(semantics)>1:return {"status":"review_conflict","selected":None}
    return {"status":"advisory_only","selected":first["id"],"execution_authorized":False}
