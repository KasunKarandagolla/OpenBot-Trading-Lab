"""Qualified *contract* for selective specialist evidence; offline mock only.
No provider transport, vault access, real billing, order or authority integration.
"""
from __future__ import annotations

VAULT_ALIAS="BASIS_API_KEY2"
MOCK_DAILY_LIMIT=2000
METHOD="basis-mock-projection-v1"
CAPABILITIES={
    "basis.profile_poc":("profile","price"),"basis.profile_vah":("profile","price"),"basis.profile_val":("profile","price"),
    "basis.flow_delta":("flow","matching_volume"),"basis.flow_buy":("flow","matching_volume"),"basis.flow_sell":("flow","matching_volume"),
    "basis.footprint_level_delta":("footprint","matching_volume"),
    "basis.book_impact_bps":("book","bps"),"basis.book_spread_bps":("book","bps"),
    "basis.oi_quantity":("derivatives","quantity"),"basis.funding_rate":("derivatives","settled_fraction"),
}
QUALITY={"qualified_mock","partial","unreconciled","discrepant","stale","unavailable","budget_blocked","unsupported"}
def fields(cap):
    kind=CAPABILITIES[cap][0]
    return {"profile":"window bucket_size basis value_area_fraction",
            "flow":"window bucket_size basis","footprint":"window bucket_size basis price_level",
            "book":"side notional_quote" if cap.endswith("impact_bps") else "",
            "derivatives":""}[kind]

def validate_params(cap,p):
    from c05_schema import obj,need,enum,integer,decimal,LANES
    obj(p,fields(cap),"basis.params")
    kind=CAPABILITIES[cap][0]
    if "window" in p:
        w=p["window"];obj(w,"mode start_ms end_ms lane minutes","basis.window")
        enum(w["mode"],{"fixed","completed_bar"},"basis.window.mode")
        if w["mode"]=="fixed":
            a=integer(w["start_ms"],"basis.start");b=integer(w["end_ms"],"basis.end",a+1)
            need(w["lane"] is None and w["minutes"] is None,"basis.window","fixed exact interval")
            span=b-a
        else:
            need(w["start_ms"] is None and w["end_ms"] is None,"basis.window","relative fields null")
            enum(w["lane"],LANES,"basis.window.lane");span=integer(w["minutes"],"basis.minutes",1,2880)*60000
        need(span<= (48*3600000 if kind=="profile" else 3600000),"basis.window","qualified envelope; no unbounded query")
        decimal(p["bucket_size"],"basis.bucket",positive=True)
        enum(p["basis"],{"base","quote"},"basis.units")
        if kind=="profile":
            from decimal import Decimal
            need(Decimal("0.5")<=decimal(p["value_area_fraction"],"basis.va")<=Decimal("0.95"),"basis.va","value area fraction")
        if kind=="footprint":decimal(p["price_level"],"basis.level",positive=True)
    if "side" in p:
        enum(p["side"],{"buy","sell"},"basis.side");decimal(p["notional_quote"],"basis.notional",positive=True)

def resolve_window(params,now):
    from c05_schema import LANES
    w=params.get("window")
    if not w:return None,None
    if w["mode"]=="fixed":return w["start_ms"],w["end_ms"]
    step=LANES[w["lane"]];end=((now+1)//step)*step
    return end-w["minutes"]*60000,end

def demand(metric,now):
    """Canonical provider demand; callers must apply profile, deadline, shared budget."""
    from c05_schema import digest,validate_metric
    validate_metric(metric,"basis.demand")
    cap=metric["capability"];a,b=resolve_window(metric["params"],now)
    if b is not None and (a<0 or b>now+1 or now-a>48*3600000):return None
    req=dict(provider="basis",venue="binance",market="usdm_perpetual",symbol=metric["symbol"],
             capability=cap,params=metric["params"],window_start_ms=a,window_end_ms=b,method_version=METHOD)
    # Field projections remain exact metric keys; compatible underlying operations
    # can share provider acquisitions (profile POC/VAH/VAL, flow buy/sell/delta).
    family=CAPABILITIES[cap][0]
    operation={**req,"capability":family}
    return {**req,"request_key":digest(req),"operation_key":digest(operation),"mode":"offline_fixture"}

def validate_fact(values,o):
    from c05_schema import obj,need,enum,integer,decimal,hexhash
    obj(values,"capability params window_start_ms window_end_ms status complete capped levels_shown levels_total reconciliation value payload_sha256 method_version authority","basis.fact")
    cap=enum(values["capability"],CAPABILITIES,"basis.capability");p=values["params"];validate_params(cap,p)
    need(values["authority"]=="synthetic_fixture_only" and values["method_version"]==METHOD,"basis.fact","no real authority in WP1")
    enum(values["status"],QUALITY,"basis.status")
    need(type(values["complete"]) is bool and type(values["capped"]) is bool,"basis.fact","strict coverage flags")
    for k in ("levels_shown","levels_total"):
        if values[k] is not None:integer(values[k],"basis."+k,0,100000)
    if values["levels_shown"] is not None or values["levels_total"] is not None:
        need(values["levels_shown"] is not None and values["levels_total"] is not None and values["levels_shown"]<=values["levels_total"],"basis.fact","row count")
    enum(values["reconciliation"],{"complete_reconciled","provider_complete_unreconciled","provider_complete_discrepant","partial","not_applicable"},"basis.reconciliation")
    hexhash(values["payload_sha256"],"basis.payload")
    a,b=resolve_window(p,o["event_ms"])
    need((values["window_start_ms"],values["window_end_ms"])==(a,b),"basis.fact","window mismatch")
    if b is not None:need(a>=0 and o["event_ms"]==b-1,"basis.fact","closed exclusive interval end")
    if values["status"]=="qualified_mock":
        kind=CAPABILITIES[cap][0]
        need(o["quality"]=="qualified" and values["complete"] and not values["capped"],"basis.fact","incomplete mock evidence")
        if kind in {"profile","flow","footprint"}:
            need(values["reconciliation"]=="complete_reconciled" and values["levels_total"] is not None and values["levels_total"]>0 and values["levels_total"]==values["levels_shown"],"basis.fact","full reconciled distribution required")
        else:need(values["reconciliation"]=="not_applicable","basis.fact","snapshot quality separate from reconciliation")
        unit=CAPABILITIES[cap][1]
        decimal(values["value"],"basis.value",positive=unit=="price",nonnegative=unit in ("quantity","bps") or cap.endswith(("_buy","_sell")))
    else:
        need(o["quality"]!="qualified" and values["value"] is None,"basis.fact","nonqualified must be unknown")
    return values

def mock_fact(metric,now,value=None,*,status="qualified_mock",available_ms=None):
    """Deterministic synthetic fixture builder; no provider calls or credentials."""
    from c05_schema import observation,digest
    d=demand(metric,now)
    if d is None:raise ValueError("unreachable fixture window")
    a,b=d["window_start_ms"],d["window_end_ms"];cap=metric["capability"]
    historical=b is not None
    t=b-1 if historical else now
    v=dict(capability=cap,params=metric["params"],window_start_ms=a,window_end_ms=b,status=status,
           complete=status=="qualified_mock",capped=False,levels_shown=2 if historical else None,levels_total=2 if historical else None,
           reconciliation="complete_reconciled" if historical and status=="qualified_mock" else "partial" if historical else "not_applicable",
           value=value if status=="qualified_mock" else None,payload_sha256=digest([d,value,status]),method_version=METHOD,authority="synthetic_fixture_only")
    return observation(metric["symbol"],"specialist.fact",None,t,v,received_ms=max(t,now),available_ms=max(t,now) if available_ms is None else available_ms,quality="qualified" if status=="qualified_mock" else "unavailable")

def fact_key(values):
    from c05_schema import digest
    return digest([values["capability"],values["params"],values["window_start_ms"],values["window_end_ms"]])
