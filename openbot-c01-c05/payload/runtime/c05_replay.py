"""Offline-only WP1 fixture CLI. No service start, live activation, or networking."""
from __future__ import annotations
import argparse
import copy
import json
from pathlib import Path
from c05_schema import (FixtureBundle,LANES,MODE,decimal_text,digest,source_id,source_nodes,leaves,validate_plan,load_json,stamp_proposal,model_proposal)
from c05_store import Store

def fixture_plan(packet,revision=1):
    """Source-preserving *example form*, not an LLM or professional determination."""
    o=packet["dossier"];s=packet["scenario"];src=packet["source"];kind="trade" if s else "research_wake"
    hp=o["horizon_profile"];book=hp["book"];deadline=src["decision_ms"]+(8 if book=="tactical" else 24)*3600000
    lanes={hp["structural_lane"],hp["execution_lane"]};metrics=[];seen=set()
    for group in ("wake","readiness","invalidation","expiry"):
        for n in source_nodes(packet,group):
            for lf in leaves(n):
                if lf["kind"]=="clock_at_or_after" and group=="expiry":deadline=min(deadline,lf["at_ms"])
                if lf["kind"]=="price" and lf["observation_type"]=="closed_bar":
                    sy,la=lf["symbol"],lf["lane"];lanes.add(la);key=(sy,la)
                    if key in seen:continue
                    seen.add(key);metrics.append(dict(id="close_"+sy+"_"+la,capability="bar.close",symbol=sy,lane=la,params={},max_age_ms=lf["max_age_ms"] or LANES[la],required=False))
    if s:
        metrics.append(dict(id="entry_side",capability="live.ask" if s["direction"]=="long" else "live.bid",symbol=o["symbol"],lane=None,params={},max_age_ms=5000,required=True))
    p=dict(schema="openbot-c05-plan-v1",plan_id=source_id(packet,kind),plan_revision=revision,kind=kind,
       disposition="plan" if s and o["preparation"] in ("suitable_now","suitable_conditional") else "monitor_only",
       source=copy.deepcopy(src),instrument=dict(venue="binance",market="usdm_perpetual",symbol=o["symbol"],direction=s["direction"] if s else None,
       book=book,structural_lane=hp["structural_lane"],monitoring_lanes=sorted(lanes),conflict_group="rivals:"+digest([o["opportunity_id"]])[:24] if len(o["scenarios"])>1 else None),
       timing=dict(not_before_ms=src["decision_ms"],expiry_ms=deadline,max_source_age_ms=(8 if book=="tactical" else 24)*3600000,max_gate_age_ms=300000,intent_ttl_ms=90000 if book=="tactical" else 300000),
       metrics=metrics,rules=dict(preconditions=None,entry=None,extra_cancel=None,sequence=None,wake=None,dependencies=[],final_gate=None),
       profile=dict(normal_when=None,hot_enter=None,hot_exit=None,min_dwell_ms=300000,lead_ms=300000,fetches=[]),
       rationale="Offline source-preserving fixture: exact original qualitative conditions, no invented acceleration or cost threshold; source wake and invalidation independent.",
       obligations=[],trade=None,wake=None)
    if s:
        p["trade"]=dict(confirmation_mode="host_reassessment_required",
            entry_policy=dict(region_low=decimal_text(s["entry_region"]["low"]),region_high=decimal_text(s["entry_region"]["high"]),miss_policy="wait_within_expiry"),
            protection=dict(status="unresolved",level=None,basis=None,reason="Analytical boundary is not exchange protective policy."),
            economics=dict(reference_notional_quote=None,max_impact_bps=None,fee_rt_bps=None,fee_source="unknown",funding_policy="unresolved",reason="Reconcile actual intended-size depth, fees, relevant funding; source values not qualified."),
            management=[dict(id="review_"+r["id"],reference_ids=[r["id"]],zone_low=decimal_text(r["level"]),zone_high=decimal_text(r["level"]),price_basis="last",when=None,
                action="REVIEW",priority=i,quantity_fraction=None,quantity_basis=None,protection_reference=None,unknown_policy="hold_existing_protection_and_review") for i,r in enumerate(s["references"])])
    else:
        p["wake"]=dict(scope=o.get("fixture_research_scope","targeted"),symbols=o.get("fixture_research_symbols",[o["symbol"]]),lanes=sorted(lanes),question="Reassess retained source change: "+o["thesis"][:1500],
            reason="Original C04 wake condition; no developed trade scenario",merge_key="target:"+o["symbol"],urgency="normal",cooldown_ms=900000,request_ttl_ms=900000,rearm="after_false")
    return p

def main(argv=None):
    ap=argparse.ArgumentParser(description=__doc__)
    sub=ap.add_subparsers(dest="command",required=True)
    for name in ("prepare","validate","import","replay","status","pause","resume","cancel","requests","ack"):
        a=sub.add_parser(name)
        if name in ("prepare","validate","import","replay"):a.add_argument("--fixture",type=Path,required=True)
        if name not in ("prepare","validate"):a.add_argument("--db",type=Path,required=True)
        if name in ("validate","import","replay"):a.add_argument("--at-ms",type=int,required=True)
        if name in ("validate","import"):a.add_argument("--proposal",type=Path)
        if name=="replay":a.add_argument("--events",type=Path,required=True)
        if name in ("pause","resume","cancel"):a.add_argument("--plan-id",required=True);a.add_argument("--at-ms",type=int,required=True)
        if name=="ack":a.add_argument("--event-id",required=True);a.add_argument("--at-ms",type=int,required=True)
    args=ap.parse_args(argv)
    if args.command in ("prepare","validate","import","replay"):
        bundle=FixtureBundle(args.fixture);packets=list(bundle.packets());pairs=[(fixture_plan(x),x) for x in packets]
        proposal=getattr(args,"proposal",None)
        if proposal:
            p=load_json(proposal)
            if "source_binding_digest" in p:pairs=[(stamp_proposal(p,x),x) for x in packets if p["source_binding_digest"]==digest(x)]
            else:pairs=[(p,x) for x in packets if p["plan_id"]==source_id(x,p["kind"])]
            if len(pairs)!=1:raise ValueError("proposal source identity missing")
        if args.command=="prepare":out={"mode":MODE,"plans":[dict(proposal=model_proposal(p,x),source_packet=x) for p,x in pairs]}
        elif args.command=="validate":out=[validate_plan(p,x,args.at_ms) for p,x in pairs]
        else:
            with Store(args.db) as store:
                for p,x in pairs:
                    receipt=validate_plan(p,x,args.at_ms)
                    if not receipt["valid_shape"]:raise ValueError(receipt["errors"])
                    store.import_plan(p,x,receipt,args.at_ms)
                if args.command=="replay":
                    for record in load_json(args.events):
                        store.batch(record["observations"],record["now_ms"])
                out=store.status()
    else:
        with Store(args.db) as store:
            if args.command in ("pause","resume","cancel"):store.control(args.plan_id,args.command,args.at_ms)
            if args.command=="ack":store.ack_mock(args.event_id,"offline_mock",{"event_id":args.event_id,"accepted_diagnostic":True},args.at_ms)
            out=store.status()
            if args.command=="requests":out=out["research_requests"]
    print(json.dumps(out,ensure_ascii=False,indent=2,allow_nan=False))
    return 0

if __name__=="__main__":raise SystemExit(main())
