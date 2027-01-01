"""C05 WP1 portable contract and fixture adapter. No live authority or I/O except fixture reads.
The explicit offline-only projection permits null unavailable publication pins; WP2 must
implement authoritative source binding, not reinterpret this receipt as an active import.
"""
from __future__ import annotations
import copy
import hashlib
import json
import math
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path

import c05_basis as basis
from c04_conditions import validate_condition
from c04_scenario_state import contract_blockers
from c04_state import canonical_digest as c04_digest, collect_dossier_handles

VERSION = "c05-wp1-v3"
MODE = "offline_fixture"
LANES = {"1m":60000,"5m":300000,"15m":900000,"1h":3600000,"4h":14400000,"1d":86400000}
STRUCTURAL = {"15m","1h","4h","1d"}
GROUPS = ("wake","readiness","invalidation","expiry")
OPS = {"lt","lte","gt","gte","eq"}
PROFILES = ("sentinel","normal","hot","final")
SOURCE_TRADE = "c04_run_id source_run_id source_cutoff_ms decision_ms opportunity_id opportunity_revision scenario_id base_state_revision bound_state_revision draft_sha256 receipt_sha256 dossier_sha256 conditions_sha256 source_handover_sha256 snapshot_sha256 publication_sha256 handles"
SOURCE_WAKE = "source_run_id source_cutoff_ms decision_ms bound_state_revision context_sha256 boundary_id handles target_refs"
PLAN_FIELDS = "schema plan_id plan_revision kind disposition source instrument timing metrics rules profile rationale obligations trade wake"
ID = re.compile(r"[A-Za-z0-9_.:-]{1,160}\Z")
SYMBOL = re.compile(r"[A-Z0-9_]{2,40}\Z")
HEX = re.compile(r"[a-f0-9]{64}\Z")
DEC = re.compile(r"-?(?:0|[1-9][0-9]{0,23})(?:\.[0-9]{1,18})?\Z")

class ContractError(ValueError):
    def __init__(self,path,code,message):
        self.item = dict(path=path,code=code,message=message)
        super().__init__(f"{path}: {code}: {message}")

def need(ok,p,m,code="invalid"):
    if not ok: raise ContractError(p,code,m)

def obj(v,fields,p):
    need(type(v) is dict and set(v)==set(fields.split()),p,"exact fields required: "+fields)

def arr(v,p,n=128):
    need(type(v) is list and len(v)<=n,p,f"array, maximum {n}")
    return v

def integer(v,p,lo=0,hi=2**63-1):
    need(type(v) is int and lo<=v<=hi,p,f"integer in [{lo},{hi}]")
    return v

def string(v,p,maxlen=4096):
    need(type(v) is str and 0<len(v)<=maxlen and bool(v.strip()),p,"nonempty bounded string")
    return v

def ident(v,p):
    need(type(v) is str and ID.fullmatch(v) is not None,p,"identifier")
    return v

def symbol(v,p):
    need(type(v) is str and SYMBOL.fullmatch(v) is not None,p,"canonical symbol")
    return v

def enum(v,choices,p):
    need(type(v) is str and v in choices,p,"unexpected enum")
    return v

def boolean(v,p):
    need(type(v) is bool,p,"strict boolean")
    return v

def digest(v):
    return hashlib.sha256(json.dumps(v,sort_keys=True,ensure_ascii=False,separators=(",",":"),allow_nan=False).encode()).hexdigest()

def filehash(raw): return hashlib.sha256(raw).hexdigest()

def hexhash(v,p):
    need(type(v) is str and HEX.fullmatch(v) is not None,p,"sha256")
    return v

def decimal(v,p="decimal",positive=False,nonnegative=False):
    need(type(v) is str and DEC.fullmatch(v) is not None,p,"bounded non-exponent decimal string")
    n=Decimal(v)
    need(v!="-0" and not ("." in v and v.endswith("0")),p,"canonical decimal string required")
    need(not positive or n>0,p,"positive value")
    need(not nonnegative or n>=0,p,"nonnegative value")
    return n

def decimal_text(v):
    n=Decimal(str(v))
    if not n.is_finite(): raise ValueError("nonfinite decimal")
    if n==0:return "0"
    # Calculation values are rounded at 18 fractional digits, not source levels.
    s=format(n,"f")
    if "." in s:
        if len(s.split(".")[1])>18: s=format(n.quantize(Decimal("1e-18")),"f")
        s=s.rstrip("0").rstrip(".")
    if s=="-0":s="0"
    decimal(s)
    return s

def strict_loads(raw):
    def pairs(items):
        result={}
        for k,v in items:
            need(k not in result,"json","duplicate key","duplicate_key")
            result[k]=v
        return result
    def reject(v): raise ContractError("json","nonfinite",v)
    def finite_float(v):
        n=float(v)
        if not math.isfinite(n):reject(v)
        return n
    need(len(raw)<=8*1024*1024,"json","input cap exceeded")
    try:
        v=json.loads(raw,object_pairs_hook=pairs,parse_constant=reject,parse_float=finite_float)
        return v
    except (ValueError,TypeError,RecursionError) as e:
        if isinstance(e,ContractError):raise
        raise ContractError("json","decode",str(e)) from e

def load_json(path):return strict_loads(Path(path).read_bytes())

def unique_list(vals,p,fn,limit=128):
    arr(vals,p,limit)
    for v in vals: fn(v,p)
    need(len(set(vals))==len(vals),p,"duplicates")
    return vals

# A metric catalog is a contract, not an exchange qualification. VP is a
# bar-derived proxy using the existing exact method, never tick-reconciled.
CATALOG={}
def _cap(names,kind,params,unit,enabled=True):
    for n in names.split(): CATALOG[n]={"kind":kind,"params":params,"unit":unit,"enabled":enabled}
_cap("bar.open bar.high bar.low bar.close","bar","","price")
_cap("bar.quote_volume","bar","","quote")
_cap("bar.base_volume","bar","","base")
_cap("bar.trade_count","bar","","count")
_cap("bar.taker_buy_share","bar","basis","fraction")
_cap("bar.taker_delta","bar","basis","matching_volume")
_cap("live.last live.mark live.index live.bid live.ask","live","","price")
_cap("live.spread_bps","live","","bps")
_cap("math.atr","bar","length","price")
_cap("math.range_atr_ratio","bar","length","ratio")
_cap("math.quote_volume_ratio","bar","length baseline","ratio")
_cap("math.signed_efficiency","bar","length","fraction")
_cap("math.vwap","bar","anchor length","price")
_cap("math.bar_vp_poc math.bar_vp_vah math.bar_vp_val","bar","length bins value_area_fraction","price")
_cap("math.oi_change_fraction","oi_period","length basis","fraction")
_cap("snapshot.oi_quantity","snapshot","","quantity")
_cap("snapshot.depth_impact_bps","snapshot","side notional_quote depth_limit","bps")
_cap("snapshot.funding_rate","snapshot","","fraction")
_cap("snapshot.funding_next_ms","snapshot","","ms")
for _name,(_kind,_unit) in basis.CAPABILITIES.items():_cap(_name,"specialist",basis.fields(_name),_unit)
CATALOG_DIGEST=digest(CATALOG)

def metric_key(m):
    return digest({k:m[k] for k in ("capability","symbol","lane","params")})

def validate_metric(m,p):
    obj(m,"id capability symbol lane params max_age_ms required",p)
    ident(m["id"],p); symbol(m["symbol"],p); cap=enum(m["capability"],CATALOG,p)
    spec=CATALOG[cap]
    need(spec["enabled"],p,"capability not qualified in portable catalog","unsupported_capability")
    if spec["kind"] in ("bar","oi_period"):
        enum(m["lane"],LANES,p)
        need(spec["kind"]!="oi_period" or m["lane"]!="1m",p,"OI period requires >=5m")
    else: need(m["lane"] is None,p,"snapshot lane must be null")
    integer(m["max_age_ms"],p,1,30*86400000); boolean(m["required"],p)
    params=m["params"]; obj(params,spec["params"],p+".params")
    if spec["kind"]=="specialist":basis.validate_params(cap,params);return
    if "length" in params and params["length"] is not None:
        integer(params["length"],p,2 if cap in ("math.atr","math.range_atr_ratio") else 1,1500)
    if "length" in params and cap!="math.vwap": need(params["length"] is not None,p,"length required")
    if "basis" in params: enum(params["basis"],{"quantity"} if cap=="math.oi_change_fraction" else {"quote","base"},p)
    if "baseline" in params: enum(params["baseline"],{"median","mean"},p)
    if "bins" in params:
        integer(params["length"],p,2,1500);integer(params["bins"],p,4,200)
        need(Decimal("0.5")<=decimal(params["value_area_fraction"],p)<=Decimal("0.95"),p,"value area fraction outside canonical method")
    if "anchor" in params:
        enum(params["anchor"],{"daily_utc","weekly_utc","rolling"},p)
        need((params["anchor"]=="rolling")== (params["length"] is not None),p,"rolling requires length; anchored length null")
    if "side" in params:
        enum(params["side"],{"buy","sell"},p); decimal(params["notional_quote"],p,positive=True)
        integer(params["depth_limit"],p,1,1000)

def leaves(n):
    if n is None:return
    if n["kind"] in ("all","any"):
        for c in n["conditions"]:yield from leaves(c)
    else:yield n

def packet_conditions(packet):
    o=packet["dossier"]; s=packet["scenario"]
    return [o["conditions"]] + ([s["conditions"]] if s else [])

def source_nodes(packet,group):
    # C04 authoritatively adjudicates scenario leaves, not dossier leaves.
    # Parent wake remains independent contextual research intelligence.
    sc=packet["scenario"]
    groups=packet_conditions(packet) if group=="wake" or sc is None else [sc["conditions"]]
    return [c[group] for c in groups if c.get(group) is not None]

def source_id(packet,kind):
    o=packet["dossier"]; s=packet["scenario"]
    return "c05-"+digest([kind,o["opportunity_id"],s["scenario_id"] if s else None])[:32]

def _conditions_digest(o,s):
    return c04_digest({"opportunity":o["conditions"],"scenario":s["conditions"] if s else None})

class FixtureBundle:
    """Read-only bundle hash checks. Does NOT assert registry/snapshot qualification."""
    def __init__(self,root):
        root=Path(root)
        names=("c04_handover.draft.json","validation_receipt.json","C04_OPPORTUNITIES.draft.md")
        b=load_json(root/"bundle_receipt.json")
        need(b.get("status")=="offline_draft_only" and b.get("production_routable") is False,"bundle","offline only")
        need(set(b.get("files",{}))==set(names),"bundle","unexpected contents")
        raw={n:(root/n).read_bytes() for n in names}
        for n in names:need(filehash(raw[n])==b["files"][n],"bundle."+n,"hash mismatch","digest")
        d=strict_loads(raw[names[0]]);r=strict_loads(raw[names[1]])
        need(d.get("schema")=="openbot-c04-handover-v1-draft" and r.get("schema")=="openbot-c04-offline-validation-v1","bundle","source schema")
        need(r.get("valid_shape") is True and r.get("production_routable") is False and r.get("status")=="offline_draft_only","receipt","not valid offline receipt")
        for k in ("source_run_id","c04_run_id","decision_ms"):need(d[k]==r[k],"receipt."+k,"identity mismatch")
        need(filehash((root/"c03_handover.json").read_bytes())==d["source_handover_sha256"],"c03","handover hash mismatch")
        by={o["opportunity_id"]:o for o in r["opportunities"]}
        need(len(by)==len(r["opportunities"])==len(d["opportunities"]) and set(by)=={o["opportunity_id"] for o in d["opportunities"]},"receipt","opportunity coverage mismatch")
        self.draft=d; self.receipt=r;self.by=by
        self.raw_hashes={n:filehash(v) for n,v in raw.items()}
    def packets(self):
        for o in self.draft["opportunities"]:
            for s in o["scenarios"] or [None]:
                yield self.packet(o["opportunity_id"],s["scenario_id"] if s else None)
    def packet(self,opportunity_id,scenario_id):
        os=[o for o in self.draft["opportunities"] if o["opportunity_id"]==opportunity_id]
        need(len(os)==1,"source","opportunity not unique")
        o=os[0]; ss=[s for s in o["scenarios"] if s["scenario_id"]==scenario_id]
        need(len(ss)==1 if scenario_id is not None else not o["scenarios"],"source","scenario missing or mismatched")
        s=ss[0] if ss else None; d=self.draft;r=self.by[opportunity_id]
        common={k:d[k] for k in ("source_run_id","source_cutoff_ms","decision_ms")}
        if s:
            source={**common,"c04_run_id":d["c04_run_id"],"opportunity_id":opportunity_id,
                    "opportunity_revision":o["revision"],"scenario_id":scenario_id,"base_state_revision":d["base_state_revision"],
                    "bound_state_revision":None,"draft_sha256":c04_digest(d),"receipt_sha256":c04_digest(self.receipt),
                    "dossier_sha256":c04_digest(o),"conditions_sha256":_conditions_digest(o,s),
                    "source_handover_sha256":d["source_handover_sha256"],"snapshot_sha256":None,"publication_sha256":None,"handles":[]}
        else:
            source={**common,"bound_state_revision":None,"context_sha256":c04_digest(o),
                    "boundary_id":opportunity_id,"handles":[],"target_refs":[]}
        return copy.deepcopy({"schema":"openbot-c05-offline-source-v1","mode":MODE,"source":source,"dossier":o,
                "scenario":s,"receipt_row":r,"raw_hashes":self.raw_hashes,
                "asserted_handles":sorted(collect_dossier_handles(o)),"owner_assumptions":None})

def verify_packet(packet):
    obj(packet,"schema mode source dossier scenario receipt_row raw_hashes asserted_handles owner_assumptions","packet")
    need(packet["schema"]=="openbot-c05-offline-source-v1" and packet["mode"]==MODE,"packet","offline-only adapter")
    # WP1 accepts only diagnostic fixtures, even if caller labels them qualified.
    need(packet["owner_assumptions"] is None,"packet","owner assumptions not trusted in WP1")
    o,s,r,src=(packet[k] for k in ("dossier","scenario","receipt_row","source"))
    need(type(o) is dict and type(r) is dict and type(src) is dict,"packet","source records required")
    need(o["opportunity_id"]==r["opportunity_id"],"packet","receipt row mismatch")
    need(r["production_routable"] is False,"packet","receipt must be non-routable")
    for arrkey in ("blocking_evidence_and_geometry","routing_contract_blockers","scenario_contracts"):
        arr(r[arrkey],"receipt."+arrkey,256)
    boolean(r["execution_economics_unknown"],"receipt.economics")
    need(packet["asserted_handles"]==sorted(collect_dossier_handles(o)),"source","asserted handles mismatch")
    need(src["bound_state_revision"] is None and src["handles"]==[],"source","no trusted registry available in portable fixture")
    if s:
        obj(src,SOURCE_TRADE,"source")
        need(any(x==s for x in o["scenarios"]) and src["scenario_id"]==s["scenario_id"] and src["opportunity_id"]==o["opportunity_id"] and src["opportunity_revision"]==o["revision"],"source","scenario identity")
        need(src["dossier_sha256"]==c04_digest(o) and src["conditions_sha256"]==_conditions_digest(o,s),"source","dossier/conditions changed","digest")
        need(src["snapshot_sha256"] is None and src["publication_sha256"] is None,"source","offline pins must be absent")
        for k in ("draft_sha256","receipt_sha256","dossier_sha256","conditions_sha256","source_handover_sha256"):hexhash(src[k],"source."+k)
        integer(src["base_state_revision"],"source.revision")
        ident(src["c04_run_id"],"source.c04")
        integer(src["opportunity_revision"],"source.revision",1)
        rows=[x for x in r["scenario_contracts"] if x["scenario_id"]==s["scenario_id"]]
        need(len(rows)==1 and rows[0]["production_routable"] is False,"source","receipt scenario mismatch")
    else:
        obj(src,SOURCE_WAKE,"source")
        need(src["context_sha256"]==c04_digest(o) and src["boundary_id"]==o["opportunity_id"] and src["target_refs"]==[],"source","retained binding")
        if "fixture_research_scope" in o:
            need(src["source_run_id"].startswith("synthetic-"),"source","context scope is synthetic fixture only")
            enum(o["fixture_research_scope"],{"targeted","partial","complete"},"source.scope")
            unique_list(o["fixture_research_symbols"],"source.symbols",symbol,32)
    ident(src["source_run_id"],"source.run")
    integer(src["source_cutoff_ms"],"source.cutoff");integer(src["decision_ms"],"source.decision",src["source_cutoff_ms"])
    for g in packet_conditions(packet):
        need(set(g)==set(GROUPS),"source.conditions","missing source group")
        for k,n in g.items():
            if n is not None:validate_condition(n,allow_clock=k in ("wake","expiry"))
    return packet

def expr_refs(expr):
    if expr is None:return set()
    return ({expr["metric"]} if "metric" in expr else set()) | set().union(*(expr_refs(c) for c in expr.get("children",[]))) | (expr_refs(expr["child"]) if "child" in expr else set())

CONSECUTIVE_BARS_UNSUPPORTED_CAPS = frozenset(("math.oi_change_fraction",))


def supports_consecutive_bars(metric):
    """Return (supported: bool, repair_guidance: str) for `consecutive_bars` temporal AST (RC6-V05)."""
    cap = str((metric or {}).get("capability") or "")
    lane = (metric or {}).get("lane")
    if lane is None:
        return (
            False,
            f"consecutive_bars is structurally unsupported on point-in-time metric '{cap}' (lane is null); "
            f"use 'cmp'/'between' on '{cap}' or author a closed-lane 'bar.*', closed-bar 'math.*', or windowed 'v4.*' metric.",
        )
    if cap in CONSECUTIVE_BARS_UNSUPPORTED_CAPS:
        return (
            False,
            f"consecutive_bars is structurally unsupported on '{cap}'; use 'cmp' with an explicit OI period length/window_ms instead.",
        )
    if cap.startswith("bar.") or cap.startswith("math."):
        if lane not in LANES:
            return (
                False,
                f"consecutive_bars on '{cap}' requires a standard closed bar lane ({sorted(LANES)}), got {lane!r}.",
            )
        return (True, "")
    if cap.startswith("v4."):
        return (True, "")
    return (
        False,
        f"consecutive_bars is structurally unsupported on '{cap}'; supported families are closed 'bar.*', "
        f"closed-bar 'math.*' (excluding math.oi_change_fraction), and windowed 'v4.*'. Use 'cmp'/'between' instead.",
    )


def expression(n,metrics,p,count,depth=0,allow_source=False):
    need(type(n) is dict and depth<=8,p,"expression object, max depth 8")
    count[0]+=1;need(count[0]<=128,p,"max 128 expression nodes","unsupported_complexity")
    k=n.get("kind")
    if k in ("all","any"):
        obj(n,"kind children",p); vals=arr(n["children"],p,32);need(bool(vals),p,"nonempty children")
        for i,c in enumerate(vals):expression(c,metrics,f"{p}.{i}",count,depth+1,allow_source)
    elif k=="not":
        obj(n,"kind child",p);expression(n["child"],metrics,p+".child",count,depth+1,False)
    elif k in ("cmp","between","cross"):
        obj(n,{"cmp":"kind metric op value","between":"kind metric low high inclusive_low inclusive_high","cross":"kind metric direction level"}[k],p)
        need(type(n["metric"]) is str and n["metric"] in metrics,p,"undeclared metric")
        if k=="cmp":enum(n["op"],OPS,p);decimal(n["value"],p)
        elif k=="cross":
            need(metrics[n["metric"]]["lane"] is not None,p,"live crossing continuity unsupported in WP1","unsupported_capability")
            enum(n["direction"],{"above","below"},p);decimal(n["level"],p)
        else:
            lo=decimal(n["low"],p);hi=decimal(n["high"],p);need(lo<=hi,p,"inverted bounds")
            boolean(n["inclusive_low"],p);boolean(n["inclusive_high"],p)
            need(lo!=hi or n["inclusive_low"] and n["inclusive_high"],p,"empty interval")
    elif k=="consecutive_bars":
        obj(n,"kind metric op value count",p)
        need(type(n["metric"]) is str and n["metric"] in metrics,p,"undeclared metric")
        ok_cb, cb_msg = supports_consecutive_bars(metrics[n["metric"]])
        need(ok_cb, p, cb_msg, "structurally_unsupported")
        enum(n["op"],OPS,p);decimal(n["value"],p);integer(n["count"],p+".count",2,16)
    elif k=="after":obj(n,"kind at_ms",p);integer(n["at_ms"],p)
    elif k=="source_condition":
        need(allow_source,p,"source reference only in diagnostic wake")
        obj(n,"kind group",p);enum(n["group"],GROUPS,p)
    else:raise ContractError(p,"unsupported_expression","unsupported expression")

def _source_requirements(packet):
    out={}
    for group in GROUPS:
        for n in source_nodes(packet,group):
            for leaf in leaves(n):
                if leaf["kind"]=="price" and leaf["observation_type"]=="closed_bar":
                    key=(leaf["symbol"],leaf["lane"])
                    out[key]=min(out.get(key,2**63-1),leaf["max_age_ms"])
    return out

def _warmup(m):
    p=m["params"];cap=m["capability"]
    if cap=="math.range_atr_ratio":return p["length"]+2
    if cap in ("math.atr","math.signed_efficiency","math.quote_volume_ratio","math.oi_change_fraction"):return p["length"]+1
    if cap=="math.vwap":return p["length"] or p["anchor"]
    if cap.startswith("math.bar_vp_"):return p["length"]
    return 1

def _no_contradiction(n,p):
    # Detect unconditionally contradictory simple conjunctive ranges; no market proof.
    if not n:return
    terms=[]
    def collect(x):
        if x["kind"]=="all":
            for c in x["children"]:collect(c)
        elif x["kind"] in ("cmp","between"):terms.append(x)
    collect(n);bounds={}
    for a in terms:
        lo,li,hi,ui=bounds.get(a["metric"],(None,True,None,True))
        candidates=[]
        if a["kind"]=="between":candidates=[("lo",Decimal(a["low"]),a["inclusive_low"]),("hi",Decimal(a["high"]),a["inclusive_high"])]
        else:
            op=a["op"];x=Decimal(a["value"])
            if op in ("gt","gte","eq"):candidates.append(("lo",x,op!="gt"))
            if op in ("lt","lte","eq"):candidates.append(("hi",x,op!="lt"))
        for d,x,inc in candidates:
            if d=="lo":
                if lo is None or x>lo:lo,li=x,inc
                elif x==lo:li=li and inc
            else:
                if hi is None or x<hi:hi,ui=x,inc
                elif x==hi:ui=ui and inc
        need(lo is None or hi is None or lo<hi or lo==hi and li and ui,p,"contradictory simple conditions")
        bounds[a["metric"]]=(lo,li,hi,ui)


def _canonical_decimal_field(value):
    if type(value) is str and DEC.fullmatch(value):
        return decimal_text(value)
    return value

def stamp_proposal(proposal,packet,revision=1):
    """Host-only offline compilation ingress: exact packet binding, no hash copying.
    Accept typed model-authored fields; canonical plan still independently validates."""
    verify_packet(packet);integer(revision,"revision",1)
    fields=set(PLAN_FIELDS.split())-{"schema","plan_id","plan_revision","source"}
    need(type(proposal) is dict and set(proposal)==fields|{"source_binding_digest"},"proposal","exact model fields plus binding")
    need(proposal["source_binding_digest"]==digest(packet),"proposal","source binding mismatch","digest")
    p=copy.deepcopy({k:v for k,v in proposal.items() if k!="source_binding_digest"})
    kind=p["kind"];need(kind in ("trade","research_wake") and (kind=="trade")==bool(packet["scenario"]),"proposal","kind mismatch")
    p.update(schema="openbot-c05-plan-v1",plan_id=source_id(packet,kind),plan_revision=revision,source=copy.deepcopy(packet["source"]))
    if p["instrument"] is not None:
        need("conflict_group" not in p["instrument"],"proposal","host owns conflict_group")
        o=packet["dossier"]
        p["instrument"]["conflict_group"]="rivals:"+digest([o["opportunity_id"]])[:24] if len(o["scenarios"])>1 else None
    # Only fields known to carry decimals, and only strings within DEC's exact precision bound.
    def walk(v):
        if isinstance(v,list):
            for x in v:walk(x)
        elif isinstance(v,dict):
            for k,x in list(v.items()):
                if k in {"value","level","low","high","region_low","region_high","zone_low","zone_high","quantity_fraction","value_area_fraction","notional_quote","reference_notional_quote","max_impact_bps","fee_rt_bps","bucket_size","price_level"}:
                    v[k]=_canonical_decimal_field(x)
                else:walk(x)
    for key in ("metrics","rules","profile","trade"):walk(p[key])
    return p

def model_proposal(plan,packet):
    """Compact form template; host identity is not editable by model."""
    p=copy.deepcopy({k:v for k,v in plan.items() if k not in ("schema","plan_id","plan_revision","source")})
    if p["instrument"] is not None:p["instrument"].pop("conflict_group",None)
    p["source_binding_digest"]=digest(packet)
    return p

def validate_plan(plan,packet,created_ms):
    """Strict shape/source validation, deterministic receipt. Never permits live handoff."""
    errors=[];pending=[];req=[];p=copy.deepcopy(plan)
    try:
        verify_packet(packet);integer(created_ms,"created_ms")
        req,pending=_validate(p,packet)
    except ContractError as e:errors.append(e.item)
    except (KeyError,TypeError,ValueError,InvalidOperation,RecursionError,OverflowError,AttributeError) as e:errors.append(dict(path="plan",code="invalid",message=str(e)))
    def safe_digest(v):
        try:return digest(v)
        except (ValueError,TypeError,RecursionError):return None
    d=p if type(p) is dict else {}
    return dict(schema="openbot-c05-validation-v1",plan_id=d.get("plan_id"),plan_revision=d.get("plan_revision"),
        plan_digest=safe_digest(p),source_binding_digest=safe_digest(packet),release=VERSION,capability_catalog_digest=CATALOG_DIGEST,
        created_ms=created_ms,mode=MODE,valid_shape=not errors,monitor_allowed=not errors and d.get("disposition")!="deferred",
        handoff_possible=False,errors=errors,pending_obligations=pending,effective_data_requirements=req,
        allowed_authority="offline_diagnostic_only",production_routable=False,execution_authorized=False)

def _validate(p,packet):
    obj(p,PLAN_FIELDS,"plan");need(p["schema"]=="openbot-c05-plan-v1","schema","schema")
    kind=enum(p["kind"],{"trade","research_wake"},"kind")
    need((kind=="trade")==bool(packet["scenario"]),"kind","source kind mismatch")
    need(p["plan_id"]==source_id(packet,kind),"plan_id","host pinned identity")
    integer(p["plan_revision"],"plan_revision",1);need(p["source"]==packet["source"],"source","host pin mismatch","digest")
    disp=enum(p["disposition"],{"plan","monitor_only","deferred"},"disposition")
    string(p["rationale"],"rationale")
    obligations={}
    for x in arr(p["obligations"],"obligations"):
        obj(x,"id class detail","obligation");ident(x["id"],"obligation.id");enum(x["class"],{"evidence","judgment","economics","management","authority","capability"},"obligation.class");string(x["detail"],"obligation.detail")
        need(x["id"] not in obligations,"obligations","duplicate id");obligations[x["id"]]=x
    def add(id,cls,detail):obligations["host:"+id]={"id":"host:"+id,"class":cls,"detail":detail}
    add("authority","authority","offline source, no authoritative C04 publication, registry or snapshot binding")
    if disp=="deferred":
        need(p["instrument"] is None and p["trade"] is None and p["wake"] is None and p["metrics"]==[] and p["rules"]=={} and p["profile"]=={} and p["timing"] is None,"deferred","explicit empty record")
        need(bool(p["obligations"]),"deferred","reason/obligation required")
        return [],list(obligations.values())
    o,s=packet["dossier"],packet["scenario"];r=packet["receipt_row"]; inst=p["instrument"]
    obj(inst,"venue market symbol direction book structural_lane monitoring_lanes conflict_group","instrument")
    need(inst["venue"]=="binance" and inst["market"]=="usdm_perpetual","instrument","venue/market")
    need(inst["symbol"]==o["symbol"],"instrument","symbol source mismatch");symbol(inst["symbol"],"instrument.symbol")
    hp=o.get("horizon_profile",{});need(inst["book"]==hp.get("book") and inst["structural_lane"]==hp.get("structural_lane"),"instrument","book/lane source mismatch")
    enum(inst["structural_lane"],STRUCTURAL,"instrument.structural_lane")
    if inst["book"] is not None:enum(inst["book"],{"swing","tactical"},"instrument.book")
    else:need(disp=="monitor_only","instrument.book","unknown book monitor only")
    unique_list(inst["monitoring_lanes"],"lanes",lambda x,p:enum(x,LANES,p),6)
    expected_group="rivals:"+digest([o["opportunity_id"]])[:24] if len(o["scenarios"])>1 else None
    need(inst["conflict_group"]==expected_group,"instrument.conflict_group","host conflict identity mismatch")
    need(inst["direction"]==(s["direction"] if s else None),"instrument.direction","source mismatch")
    tm=p["timing"];obj(tm,"not_before_ms expiry_ms max_source_age_ms max_gate_age_ms intent_ttl_ms","timing")
    for k in tm:integer(tm[k],"timing."+k,1)
    decision=packet["source"]["decision_ms"];agecap=(8 if inst["book"]=="tactical" else 24)*3600000
    need(decision<=tm["not_before_ms"]<tm["expiry_ms"]<=decision+tm["max_source_age_ms"] and tm["max_source_age_ms"]<=agecap,"timing","invalid source age/window")
    need(tm["max_gate_age_ms"]<=tm["max_source_age_ms"] and tm["intent_ttl_ms"]<=tm["max_gate_age_ms"],"timing","gate/intent cap")
    # For simple clock expiry and OR children a definite clock cannot be lengthened.
    def clock_caps(n):
        if not n:return []
        if n["kind"]=="clock_at_or_after":return [n["at_ms"]]
        return sum((clock_caps(c) for c in n.get("conditions",[])),[]) if n["kind"]=="any" else []
    caps=sum((clock_caps(n) for n in source_nodes(packet,"expiry")),[])
    need(not caps or tm["expiry_ms"]<=min(caps),"timing","extends source clock expiry")
    metrics={}
    for i,m in enumerate(arr(p["metrics"],"metrics")):
        validate_metric(m,f"metrics.{i}");need(m["id"] not in metrics,"metrics","duplicate id")
        need(m["lane"] is None or m["lane"] in inst["monitoring_lanes"],"metrics","lane not declared")
        # Only source symbol and explicitly source-bound benchmark symbols may be acquired offline.
        allowed={o["symbol"]}|{n["symbol"] for g in packet_conditions(packet) for root in g.values() for n in leaves(root) if n["kind"]=="price"}
        if o.get("dependency_links"):allowed|={"BTCUSDT","ETHUSDT"}
        need(m["symbol"] in allowed,"metrics","unbound instrument")
        metrics[m["id"]]=m
    rules=p["rules"];obj(rules,"preconditions entry extra_cancel sequence wake dependencies final_gate","rules")
    count=[0]; early=set(); stage_refs=set(); mandatory=set()
    def check(n,path,early_rule=True,source=False):
        if n is not None:
            expression(n,metrics,path,count,allow_source=source)
            if early_rule:early.update(expr_refs(n))
    for k in ("preconditions","entry","extra_cancel","wake"):
        check(rules[k],"rules."+k,early_rule=k in ("extra_cancel","wake"),source=(k=="wake"))
        if k in ("preconditions","entry"):mandatory.update(expr_refs(rules[k]))
    check(rules["final_gate"],"rules.final_gate",False)
    final_refs=expr_refs(rules["final_gate"])
    mandatory.update(final_refs)
    _no_contradiction({"kind":"all","children":[n for n in (rules["preconditions"],rules["entry"],rules["final_gate"]) if n]},"rules")
    # Momentary side quote/spread belongs to execution readiness, not a judgment episode.
    for mid in expr_refs(rules["preconditions"])|expr_refs(rules["entry"]):
        need(metrics[mid]["capability"] not in ("live.bid","live.ask","live.spread_bps"),"rules","quote/spread belongs to final_gate")
    seq=rules["sequence"]
    if seq is not None:
        obj(seq,"stages reset_if max_resets completion_ttl_ms","sequence");st=arr(seq["stages"],"sequence.stages",8);need(len(st)>=2,"sequence","two or more stages")
        integer(seq["max_resets"],"sequence.max_resets",0,32);integer(seq["completion_ttl_ms"],"sequence.ttl",1,tm["max_source_age_ms"])
        seen=set()
        for i,x in enumerate(st):
            obj(x,"id when min_distinct_bars lane max_wait_ms","stage");ident(x["id"],"stage.id");need(x["id"] not in seen,"stage","duplicate id");seen.add(x["id"])
            integer(x["min_distinct_bars"],"stage.count",1,1500);integer(x["max_wait_ms"],"stage.wait",1,tm["max_source_age_ms"])
            need(x["when"] is not None,"stage","condition required");check(x["when"],f"stage.{i}",False)
            refs=expr_refs(x["when"]);need(bool(refs),"stage","actual observation required")
            if x["lane"] is not None:
                enum(x["lane"],LANES,"stage.lane");need(any(metrics[z]["lane"]==x["lane"] for z in refs),"stage","no event on stage lane")
                need((x["min_distinct_bars"]-1)*LANES[x["lane"]]<x["max_wait_ms"],"stage","impossible streak")
            else:need(x["min_distinct_bars"]==1,"stage","event stage count must be one")
            mandatory.update(refs);stage_refs.update(refs)
        check(seq["reset_if"],"sequence.reset_if")
    depids=set()
    for d in arr(rules["dependencies"],"dependencies",32):
        obj(d,"id condition role on_false on_unknown reason","dependency");ident(d["id"],"dep.id");need(d["id"] not in depids,"dep","duplicate");depids.add(d["id"])
        role=enum(d["role"],{"required","supporting","research"},"dep.role");enum(d["on_false"],{"pause","cancel","request","observe"},"dep.on_false");enum(d["on_unknown"],{"block","observe"},"dep.on_unknown");string(d["reason"],"dep.reason")
        need(d["on_false"]!="cancel","dep","new terminal dependency not supported offline; preserve source invalidation")
        if role=="required":need(d["on_unknown"]=="block","dep","mandatory unknown must block")
        else:need(d["on_false"] in ("request","observe") and d["on_unknown"]=="observe","dep","nonmandatory cannot veto")
        need(d["condition"] is not None,"dep","required condition");check(d["condition"],"dep.condition")
        if role=="required":mandatory.update(expr_refs(d["condition"]))
    prof=p["profile"];obj(prof,"normal_when hot_enter hot_exit min_dwell_ms lead_ms fetches","profile")
    for k in ("normal_when","hot_enter","hot_exit"):check(prof[k],"profile."+k,k!="hot_exit")
    need((prof["hot_enter"] is None)==(prof["hot_exit"] is None) and (prof["hot_enter"] is None or prof["hot_enter"]!=prof["hot_exit"]),"profile","distinct enter and exit needed")
    integer(prof["min_dwell_ms"],"profile.dwell")
    if prof["lead_ms"] is not None:integer(prof["lead_ms"],"profile.lead",0,LANES[inst["structural_lane"]])
    fetch={}
    for f in arr(prof["fetches"],"fetches"):
        obj(f,"metric_id profile poll_ms min_interval_ms max_calls","fetch");mid=f["metric_id"]
        need(type(mid) is str and mid in metrics and mid not in fetch,"fetch","duplicate/unknown metric");enum(f["profile"],PROFILES,"fetch.profile")
        for k in ("poll_ms","min_interval_ms","max_calls"):
            if f[k] is not None:integer(f[k],"fetch."+k,1)
        if f["poll_ms"] is not None and f["min_interval_ms"] is not None:need(f["poll_ms"]>=f["min_interval_ms"],"fetch","poll below throttle")
        need(not(mid in early and f["profile"]!="sentinel"),"fetch","earlier safety/escalation input must be sentinel","unreachable")
        need(not(mid in (expr_refs(rules["preconditions"])|expr_refs(rules["entry"])|stage_refs|expr_refs(prof["hot_exit"])) and f["profile"]=="final"),"fetch","circular/late input","unreachable")
        if f["profile"]=="hot":need(prof["hot_enter"] is not None,"fetch","hot profile has no activation predicate","unreachable")
        if metrics[mid]["capability"].startswith(("snapshot.depth","basis.")):need(f["max_calls"] is not None and f["min_interval_ms"] is not None,"fetch","expensive call bound and throttle required")
        if metrics[mid]["capability"].startswith("basis."):need(f["profile"]!="sentinel","fetch","specialist sentinel unsupported until host qualification","unreachable")
        fetch[mid]=f
    # Baseline source lane is always active, even if profile does not mention it.
    req=[]
    for (sy,la),age in sorted(_source_requirements(packet).items()):
        req.append(dict(key=digest(["bar.close",sy,la]),metric_id=None,capability="bar.close",symbol=sy,lane=la,params={},max_age_ms=age,profile="sentinel",warmup=1,required=True,poll_ms=None,min_interval_ms=None,max_calls=None))
        need(la in inst["monitoring_lanes"],"lanes","source lane missing")
    for mid,m in metrics.items():
        f=fetch.get(mid,{});cap=m["capability"];is_early=mid in early
        if cap.startswith(("snapshot.depth","basis.")):need(mid in fetch,"fetch","expensive provider requires explicit fetch cap")
        if cap.startswith("basis."):add("basis_"+mid,"capability","specialist mock only; actual provider, reconciliation and scope unqualified")
        required=m["required"] or mid in mandatory
        # Safety/escalation stays sentinel; stage and final requirements remain distinct.
        req.append(dict(key=metric_key(m),metric_id=mid,capability=cap,symbol=m["symbol"],lane=m["lane"],params=m["params"],max_age_ms=m["max_age_ms"],profile="sentinel" if is_early else f.get("profile","final" if mid in final_refs and not (kind=="trade" and cap==("live.ask" if inst["direction"]=="long" else "live.bid") and m["symbol"]==inst["symbol"]) and mid not in (expr_refs(rules["preconditions"])|expr_refs(rules["entry"])|stage_refs|expr_refs(prof["hot_exit"])) else "normal"),warmup=_warmup(m),required=required,poll_ms=f.get("poll_ms"),min_interval_ms=f.get("min_interval_ms"),max_calls=f.get("max_calls")))
    if kind=="trade":
        need(p["wake"] is None,"wake","trade wake object null")
        t=p["trade"];obj(t,"confirmation_mode entry_policy protection economics management","trade")
        need(t["confirmation_mode"]=="host_reassessment_required","trade","no confirmation bypass")
        ep=t["entry_policy"];obj(ep,"region_low region_high miss_policy","entry_policy")
        lo=decimal(ep["region_low"],"entry.low",positive=True);hi=decimal(ep["region_high"],"entry.high",positive=True)
        sl=Decimal(str(s["entry_region"]["low"]));sh=Decimal(str(s["entry_region"]["high"]));inv=Decimal(str(s["invalidation"]["level"]))
        need(sl<=lo<=hi<=sh,"entry_policy","entry widens source region")
        need(inv<lo if s["direction"]=="long" else inv>hi,"entry_policy","invalid risk across region")
        enum(ep["miss_policy"],{"wait_within_expiry","cancel_missed_move"},"entry_policy")
        q=t["protection"];obj(q,"status level basis reason","protection")
        enum(q["status"],{"reference_only","unresolved"},"protection.status");string(q["reason"],"protection.reason")
        if q["status"]=="unresolved":need(q["level"] is None and q["basis"] is None,"protection","unresolved must have null fields")
        else:
            # No new order reference can be asserted. Explicitly source-bound analytical reference only.
            need(decimal(q["level"],"protection.level",positive=True)==inv,"protection","unbound reference")
            enum(q["basis"],{"mark","last"},"protection.basis")
        add("protection","management","no owner/executor protective policy qualified in offline fixture")
        eco=t["economics"];obj(eco,"reference_notional_quote max_impact_bps fee_rt_bps fee_source funding_policy reason","economics")
        for k in ("reference_notional_quote","max_impact_bps","fee_rt_bps"):
            if eco[k] is not None:decimal(eco[k],"economics."+k,positive=k=="reference_notional_quote",nonnegative=True)
        if eco["max_impact_bps"] is not None:
            need(eco["reference_notional_quote"] is not None,"economics","impact threshold requires intended reference notional")
            impact=[r for r in req if r["capability"] in ("snapshot.depth_impact_bps","basis.book_impact_bps") and r["symbol"]==inst["symbol"] and r["params"]["side"]==("buy" if inst["direction"]=="long" else "sell") and r["params"]["notional_quote"]==eco["reference_notional_quote"] and r["required"] and r["profile"]=="final"]
            need(bool(impact),"economics","impact ceiling requires matching mandatory final size and side measurement")
        need(eco["fee_rt_bps"] is None and eco["fee_source"]=="unknown","economics","fee requires verified owner config; unavailable in WP1 fixture")
        enum(eco["funding_policy"],{"check_if_relevant","unresolved"},"economics.funding");string(eco["reason"],"economics.reason")
        add("economics","economics","intended-size impact, fees and relevant carry not host-qualified")
        references={ref["id"]:Decimal(str(ref["level"])) for ref in s["references"]}
        midset=set()
        for a in arr(t["management"],"management",32):
            obj(a,"id reference_ids zone_low zone_high price_basis when action priority quantity_fraction quantity_basis protection_reference unknown_policy","management")
            ident(a["id"],"management.id");need(a["id"] not in midset,"management","duplicate id");midset.add(a["id"])
            ids=unique_list(a["reference_ids"],"management.references",ident,32);need(bool(ids) and set(ids)<=set(references),"management","unbound obstacle")
            zlo=decimal(a["zone_low"],"management.low",positive=True);zhi=decimal(a["zone_high"],"management.high",positive=True)
            need(zlo==min(references[k] for k in ids) and zhi==max(references[k] for k in ids),"management","unbound zone expansion")
            enum(a["price_basis"],{"last","mark","bid","ask","closed_bar"},"management.basis")
            ac=enum(a["action"],{"HOLD","REVIEW","EXIT_REQUEST","REDUCE_REQUEST","PROTECT_REQUEST"},"management.action");integer(a["priority"],"management.priority")
            need(a["unknown_policy"]=="hold_existing_protection_and_review","management","unknown policy")
            if a["quantity_fraction"] is not None:
                need(Decimal(0)<decimal(a["quantity_fraction"],"management.fraction")<=1,"management","fraction")
                enum(a["quantity_basis"],{"initial_filled","remaining_filled"},"management.quantity_basis")
            else:need(a["quantity_basis"] is None,"management","quantity basis without fraction")
            if ac=="REDUCE_REQUEST":need(a["quantity_fraction"] is not None,"management","reduce requires exact fraction")
            need(a["protection_reference"] is None,"management","new protective action reference deferred to executor policy")
            need(ac!="PROTECT_REQUEST","management","protect request needs independently approved protection; not in fixture")
            check(a["when"],"management.when",False)
        side="live.ask" if inst["direction"]=="long" else "live.bid"
        need(sum(m["capability"]==side and m["symbol"]==inst["symbol"] for m in metrics.values())==1,"metrics","exactly one side quote required")
        side_id=next(m["id"] for m in metrics.values() if m["capability"]==side and m["symbol"]==inst["symbol"])
        need(next(r for r in req if r["metric_id"]==side_id)["profile"]!="final","fetch","side quote required before final acquisition","unreachable")
        blockers=contract_blockers(s,symbol=o["symbol"])+r["blocking_evidence_and_geometry"]+r["routing_contract_blockers"]
        if blockers or o["preparation"] not in ("suitable_now","suitable_conditional") or any(x["contract_blockers"] for x in r["scenario_contracts"] if x["scenario_id"]==s["scenario_id"]):
            need(disp=="monitor_only","disposition","source not preparation eligible","source_blocked")
            add("source_blocked","evidence","source monitor only or contract blockers")
        if any(n["observation_type"]=="live_snapshot" for root in source_nodes(packet,"invalidation") for n in leaves(root) if n["kind"]=="price"):
            need(disp=="monitor_only","disposition","live-only path coverage not proven")
            add("live_path","evidence","live snapshot invalidation not replay-qualified")
        qual=sorted({n["id"] for group in GROUPS if group!="wake" for root in source_nodes(packet,group) for n in leaves(root) if n["kind"] in ("qualitative","event_confirmed")})
        if qual:add("qualitative","judgment","source-scoped judgment remains required: "+", ".join(qual))
        for i,ob in enumerate(o.get("c05_obligations",[])):add("c04_"+str(i),"evidence",ob)
    else:
        need(p["trade"] is None,"trade","research only")
        w=p["wake"];obj(w,"scope symbols lanes question reason merge_key urgency cooldown_ms request_ttl_ms rearm","wake")
        enum(w["scope"],{"targeted","partial","complete"},"wake.scope")
        # Retained single-instrument fixture cannot justify wider scope by itself.
        allowed_scope=o.get("fixture_research_scope","targeted")
        allowed_symbols=o.get("fixture_research_symbols",[o["symbol"]])
        need(w["scope"]==allowed_scope and w["symbols"]==allowed_symbols,"wake","scope/symbols exceed exact source boundary")
        unique_list(w["lanes"],"wake.lanes",lambda x,p:enum(x,LANES,p),6)
        string(w["question"],"wake.question");string(w["reason"],"wake.reason");ident(w["merge_key"],"wake.merge_key")
        enum(w["urgency"],{"normal","time_sensitive"},"wake.urgency");enum(w["rearm"],{"once","after_false"},"wake.rearm")
        integer(w["cooldown_ms"],"wake.cooldown",1);integer(w["request_ttl_ms"],"wake.ttl",1,tm["max_source_age_ms"])
    return sorted(req,key=lambda x:(x["key"],x["metric_id"] or "")),list(obligations.values())

OBS_FIELDS="schema event_id capability_version venue market symbol data_kind lane natural_key event_ms received_ms available_ms values closed quality coverage_ref source_sha256"
OBS_KINDS={"bar","live.quote","live.last","live.mark","live.index","snapshot.depth","snapshot.oi_quantity","oi_period","snapshot.funding_rate","snapshot.funding_next_ms","specialist.fact"}

def _observation_content(o):
    return {k:o[k] for k in ("venue","market","symbol","data_kind","lane","event_ms","values","closed","quality","coverage_ref")}

def validate_observation(o):
    obj(o,OBS_FIELDS,"observation");need(o["schema"]=="openbot-c05-observation-v1" and o["capability_version"]==VERSION,"observation","version")
    need(o["venue"]=="binance" and o["market"]=="usdm_perpetual","observation","venue")
    symbol(o["symbol"],"observation.symbol");kind=enum(o["data_kind"],OBS_KINDS,"observation.kind")
    t=integer(o["event_ms"],"observation.event");rec=integer(o["received_ms"],"observation.received",t);integer(o["available_ms"],"observation.available",rec)
    enum(o["quality"],{"qualified","partial","conflict","unavailable"},"observation.quality")
    if o["coverage_ref"] is not None:string(o["coverage_ref"],"observation.coverage_ref",256)
    if kind in ("bar","oi_period"):
        enum(o["lane"],LANES,"observation.lane");need(t%LANES[o["lane"]]==LANES[o["lane"]]-1,"observation","closed grid")
        need(o["closed"] is True,"observation","only complete closed observations accepted")
        if kind=="oi_period":need(o["lane"]!="1m","observation","OI period")
    else:need(o["lane"] is None and o["closed"] is None,"observation","snapshot lane/closed null")
    v=o["values"]
    if kind=="specialist.fact":basis.validate_fact(v,o)
    elif kind=="bar":
        obj(v,"o h l c v q tb tq n","bar")
        a,b,c,d=[decimal(v[x],"bar."+x,positive=True) for x in ("o","h","l","c")]
        need(c<=min(a,d)<=max(a,d)<=b,"bar","inconsistent OHLC")
        for x in ("v","q","tb","tq"):
            if v[x] is not None:decimal(v[x],"bar."+x,nonnegative=True)
        for buy,total in (("tb","v"),("tq","q")):
            need(v[buy] is None or v[total] is not None and Decimal(v[buy])<=Decimal(v[total]),"bar","taker volume invalid")
        if v["n"] is not None:integer(v["n"],"bar.trade_count")
    elif kind in ("live.quote","snapshot.depth"):
        if kind=="live.quote":
            obj(v,"bid ask","quote");need(decimal(v["bid"],"bid",positive=True)<=decimal(v["ask"],"ask",positive=True),"quote","crossed quote")
        else:
            obj(v,"bids asks","depth")
            for side in ("bids","asks"):
                levels=arr(v[side],"depth."+side,1000);need(bool(levels),"depth","empty side")
                prices=[]
                for level in levels:
                    need(type(level) is list and len(level)==2,"depth","price quantity pair");prices.append(decimal(level[0],"depth.price",positive=True));decimal(level[1],"depth.qty",positive=True)
                need(all(a>b if side=="bids" else a<b for a,b in zip(prices,prices[1:])),"depth","order/duplicate level")
            need(Decimal(v["bids"][0][0])<=Decimal(v["asks"][0][0]),"depth","crossed order book")
    else:
        obj(v,"value rate_kind" if kind=="snapshot.funding_rate" else "value","observation.values")
        if kind=="snapshot.funding_rate":enum(v["rate_kind"],{"indicated","settled"},"funding.rate_kind")
        if kind=="snapshot.funding_next_ms":integer(v["value"],"funding.next",t)
        else:decimal(v["value"],"observation.value",positive=kind.startswith("live."),nonnegative=kind in ("oi_period","snapshot.oi_quantity"))
    natural=digest([o[k] for k in ("venue","market","symbol","data_kind","lane","event_ms")]+([basis.fact_key(v)] if kind=="specialist.fact" else []))
    need(o["natural_key"]==natural,"observation","natural key mismatch")
    h=digest(_observation_content(o));need(o["source_sha256"]==h and o["event_id"]==digest([natural,h]),"observation","payload identity mismatch")
    return o

def observation(symbol,kind,lane,event_ms,values,*,received_ms=None,available_ms=None,quality="qualified"):
    """Construct an explicitly synthetic/offline normalized observation.
    Source SHA commits to fixture contents, not a Binance or registry attestation."""
    r=event_ms if received_ms is None else received_ms
    o=dict(schema="openbot-c05-observation-v1",capability_version=VERSION,venue="binance",market="usdm_perpetual",
        symbol=symbol,data_kind=kind,lane=lane,event_ms=event_ms,received_ms=r,available_ms=r if available_ms is None else available_ms,
        values=copy.deepcopy(values),closed=True if kind in ("bar","oi_period") else None,quality=quality,coverage_ref="offline_fixture")
    o["natural_key"]=digest([o[k] for k in ("venue","market","symbol","data_kind","lane","event_ms")]+([basis.fact_key(values)] if kind=="specialist.fact" else []))
    o["source_sha256"]=digest(_observation_content(o));o["event_id"]=digest([o["natural_key"],o["source_sha256"]])
    return validate_observation(o)

def synthetic_context_packet(*,boundary_id,symbol_name,lane,cutoff_ms,decision_ms,conditions,scope,affected_symbols,question):
    """Explicit synthetic context fixture; not an authoritative C01/C04 bridge.
    Lets pure scheduler/queue tests exercise targeted/partial/complete routing.
    Supplied scope is pinned to this fixture, never chosen/escalated by runtime."""
    ident(boundary_id,"boundary");symbol(symbol_name,"symbol");enum(lane,STRUCTURAL,"lane")
    o=dict(opportunity_id=boundary_id,revision=1,symbol=symbol_name,horizon_profile={"book":"swing" if lane in ("4h","1d") else "tactical","structural_lane":lane,"execution_lane":lane},
           conditions=copy.deepcopy(conditions),scenarios=[],thesis=question,preparation="not_suitable",dependency_links=[],supporting_handles=[],
           fixture_research_scope=scope,fixture_research_symbols=copy.deepcopy(affected_symbols))
    src=dict(source_run_id="synthetic-"+digest(o)[:24],source_cutoff_ms=cutoff_ms,decision_ms=decision_ms,bound_state_revision=None,context_sha256=c04_digest(o),boundary_id=boundary_id,handles=[],target_refs=[])
    r=dict(opportunity_id=boundary_id,production_routable=False,blocking_evidence_and_geometry=[],routing_contract_blockers=[],scenario_contracts=[],execution_economics_unknown=True)
    return verify_packet(dict(schema="openbot-c05-offline-source-v1",mode=MODE,source=src,dossier=o,scenario=None,receipt_row=r,raw_hashes={},asserted_handles=sorted(collect_dossier_handles(o)),owner_assumptions=None))
