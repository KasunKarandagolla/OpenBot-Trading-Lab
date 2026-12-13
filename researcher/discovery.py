"""On-demand external observations and coverage. No detector or trading path."""
from dataclasses import asdict
from .basis import BasisMCP
from .contracts import Coverage, ContractError, ResearchExecutionFailure, ResearchReport, digest, encode, now_utc, utc
from .observations import candle_observation
from .settings import MANIFEST, load_config, provider_status
from .transport import ProviderError


class _RunClock:
    """Keep causal evidence watermarks separate from the live UTC reading."""

    def __init__(self, start, report):
        self.high = self.last_wall = start
        self.report = report
        self.held = None
        self.receipt_offsets = {}
        self.last_local_receipt = {}

    def observe(self, stamp):
        self.high = max(self.high, stamp, key=utc)

    def observe_receipts(self, lane, receipts):
        # These append-only lists interleave in real time. Only compare physical
        # request brackets within the same locally stamped transport.
        previous = self.last_local_receipt.get(lane)
        for receipt in receipts[self.receipt_offsets.get(lane, 0):]:
            end = receipt['received_at_utc']
            self.observe(end)
            start = receipt.get('local_request_started_at_utc')
            if start is None:continue
            later = max(start, previous or start, key=utc)
            earlier = min(start, end, key=utc)
            if utc(earlier) < utc(later):
                self.report.setdefault('clock_anomalies', []).append({
                    'kind':'LOCAL_HTTP_UTC_REGRESSION', 'transport':lane,
                    'local_request_started_at_utc':start, 'received_at_utc':end,
                    'prior_local_receipt_utc':previous, 'elapsed_monotonic_ms':receipt.get('elapsed_ms'),
                    'seconds':(utc(later)-utc(earlier)).total_seconds(), 'original_source_times_modified':False})
            previous = end
        self.last_local_receipt[lane] = previous
        self.receipt_offsets[lane] = len(receipts)

    def sample(self, wall, *, native=False):
        regressed = utc(wall) < utc(self.last_wall)
        self.observe(wall)
        if utc(wall) < utc(self.high):
            gap = (utc(self.high)-utc(wall)).total_seconds()
            if self.held is None or self.held['conservative_known_by_bound'] != self.high:
                self.held = {'kind':'HOST_UTC_REGRESSION_OR_RECEIPT_SKEW',
                    'observed_wall_utc':wall, 'conservative_known_by_bound':self.high,
                    'seconds':gap, 'samples':0, 'raw_wall_regressions':0, 'original_source_times_modified':False}
                self.report.setdefault('clock_anomalies', []).append(self.held)
            self.held['samples'] += 1
            self.held['raw_wall_regressions'] += int(regressed)
            if gap > self.held['seconds']:
                self.held.update(seconds=gap, observed_wall_utc=wall)
        else:
            self.held = None
        self.last_wall = wall
        return wall if native else self.high


def implementation_revision():
    """Closed-source caches cannot survive a change to their analyzer code."""
    from .settings import ROOT
    return digest(encode({p.name:digest(p.read_bytes()) for p in sorted((ROOT/'researcher').glob('*.py'))}).encode())


def scan_now(*, client=None, inventory=None, config=None, started_at=None, budget=None):
    """Session 2 on-demand partial observation. No detectors or orders.

    No remote inventory call is made on the recorded Binance-denied host. The
    fallback is the five previously observed native spellings, explicitly
    provisional; it is neither a full exchange universe nor a quiet-tail cohort.
    """
    import json
    import math
    import time
    from .inventory import provisional_inventory
    from .nominations import NominationRouter
    from .screening import (BasisScreenSource, CapabilityRegistry, PartitionEngine,
                            RequestBudget, closed_cutoff, safe_error)
    from .settings import ROOT
    from .transport import PublicHTTP

    started = time.monotonic()
    started_at = started_at or now_utc()
    config = config or load_config()
    policy = config["external_discovery"]
    if inventory is None:
        artifact = ROOT / policy["observed_scope_evidence"]
        recorded = json.loads(artifact.read_text())
        captured = max(r["received_at_utc"] for r in recorded["http_receipts"])
        inventory = provisional_inventory(policy["observed_symbols"],
            source_id="SESSION1_BASIS_OBSERVED_SPELLINGS_NOT_EXCHANGE_INVENTORY",
            source_url=config["providers"]["basis"]["endpoint"], captured_at=captured,
            received_at=started_at, content_hash=digest(artifact.read_bytes()))
    inventory = inventory.at(started_at)
    registry = CapabilityRegistry(config)
    budget = budget or RequestBudget(None, retry_calls=policy["retry_budget"],
                                     interval_seconds=policy["min_request_interval_seconds"])
    client = client or BasisMCP(PublicHTTP(max_requests=None), qualification=True)
    # Same client and MCP session for all packs; no duplicate transport.
    report = {
        "schema_version": "openbot.external-discovery.v2", "created_at_utc": started_at,
        "run_id": digest((started_at + inventory.content_sha256).encode()),
        "mode": "PAUSE_UNQUALIFIED", "release": "R0_ON_DEMAND_OBSERVATION",
        "manifest_sha256": digest(MANIFEST.read_bytes()), "inventory": inventory.report(),
        "provider_status": provider_status(config), "source_faults": [], "observations": [],
        "shortlist": [], "watches": [], "near_misses": [],
        "context": {"policy": "ADVISORY_NON_VETO", "btc": "UNVERIFIED", "eth": "UNVERIFIED"},
        "nomination_routes": NominationRouter(config, inventory).coverage(),
        "trade_authorization": False, "new_orders_created": 0, "scheduling_enabled": False,
        "quiet_tail": {"status": "BLOCKED_CURRENT_INVENTORY_AND_INDEPENDENT_LIQUIDITY_COHORT",
                       "partitions_sent": 0, "not_substituted_by_provider_top_lists": True},
        "independent_numerical_oracle": "UNVERIFIED_NO_LAWFUL_ALIGNED_SAMPLE",
        "cheap_market": {"status": "DATA_UNAVAILABLE_RECORDED_HTTP_451", "observed": 0},
        "limitations": ["Authoritative complete Binance universe not established on this host",
            "Finite width3 probe is not the full CORE contract or historical compression",
            "Source accuracy, volume units and per-row history completeness unverified",
            "All F1-F9 and 31 method detectors disabled; no opportunity conclusion",
            "True profile, footprint, structural room and causal event review unavailable",
            "Free credits actually charged and sustainable cadence unknown"],
    }
    connected = True
    try:
        client.connect()
    except (ContractError, KeyError, TypeError, ValueError) as error:
        connected = False
        report["source_faults"].append({"provider": "basis", "code": safe_error(error), "phase": "connect"})
    engine = PartitionEngine(BasisScreenSource(client), budget, partition_size=policy["partition_size"])
    results = []
    for pack in registry.packs.values():
        cutoff = closed_cutoff(started_at, pack.timeframe)
        if connected:
            result = engine.run(inventory, pack, cutoff)
        else:
            result = {"pack_id": pack.id, "timeframe": pack.timeframe, "cutoff_utc": cutoff,
                "formula_version": pack.version, "formula_sha256": pack.formula_hash,
                "planned_symbols": list(inventory.symbols), "requested_symbols": [],
                "recognized_symbols": [], "returned_symbols": [], "evaluated_symbols": [],
                "matched_symbols": [], "missing_symbols": [], "not_requested_symbols": list(inventory.symbols),
                "failed_symbols": {n: "PROVIDER_CONNECT_FAILED" for n in inventory.symbols},
                "provider_added_fillers": [], "truncated_attempts": 0, "source_cutoffs": {},
                "valid_remote_core_evaluated": 0, "qualified_method_predicates_evaluated": 0,
                "attempts": [], "calculation_coverage": [], "observations": [],
                "zero_opportunities_established": False}
        result["disabled_calculations"] = {name: {**details,
            "eligible_contracts": inventory.report()["eligible_contracts"],
            "provisionally_identified_contracts": list(inventory.provisional_symbols),
            "requested_symbols": [], "recognized_symbols": [], "evaluated_symbols": [],
            "returned_symbols": [], "matched_symbols": [], "missing_symbols": [],
            "not_evaluated_symbols": list(inventory.symbols), "formula_version": pack.version,
            "source_cutoffs": {}, "quota_usage": {"charged_units": None}, "requests": 0,
            "fidelity": "INCOMPLETE_HISTORY" if details["status"] == "INCOMPLETE_HISTORY" else "DATA_UNAVAILABLE"}
            for name, details in config["packs"][pack.id]["required_outputs"].items()}
        report["observations"].extend(result.pop("observations"))
        results.append(result)
    report["packs"] = results
    report["method_coverage"] = [{"method_id": m["id"], "status": m["status"],
        "enabled": False, "evaluated_symbols": [], "eligible_contracts": inventory.report()["eligible_contracts"],
        "not_evaluated_symbols": list(inventory.symbols), "timeframes": ["1h", "15m"]} for m in config["methods"]]
    report["family_coverage"] = [{"family_id": f["id"], "status": f["status"], "enabled": False,
                                  "evaluated_symbols": []} for f in config["families"]]
    report["coverage"] = {"eligible_contracts": inventory.report()["eligible_contracts"],
        "inventory_seen": len(inventory.symbols), "denominator_status": inventory.mode,
        "cheap_market_observed": 0, "valid_remote_core_evaluated": 0,
        "qualified_specialist_evaluated": 0, "targeted_verified": 0,
        "all_market_structurally_covered": False,
        "provider_reported_scalar_evaluated_by_timeframe": {r["timeframe"]: len(r["evaluated_symbols"]) for r in results}}
    receipts = client.http.receipts
    durations = sorted(r["elapsed_ms"] for r in receipts)
    report["resources"] = {**budget.report(), "http_requests": len(receipts),
        "http_response_bytes": sum(r.get("response_bytes") or 0 for r in receipts),
        "sum_http_elapsed_ms": sum(durations), "wall_elapsed_ms": round((time.monotonic() - started) * 1000),
        "http_p50_ms": durations[(len(durations) - 1) // 2] if durations else None,
        "http_p95_ms": durations[math.ceil(len(durations) * .95) - 1] if durations else None,
        "http_failures": [r for r in receipts if r.get("http_status") is None or r["http_status"] >= 400],
        "screen_failures": [{"pack_id": p["pack_id"], "code": a["provider_error"],
                            "source_hash": a["source_hash"]}
                            for p in results for a in p["attempts"] if a["provider_error"]]}
    report["transport_receipts"] = receipts
    has_values = bool(report["observations"])
    report["operation_status"] = "PARTIAL" if has_values else "BLOCKED_OR_UNQUALIFIED"
    report["mode"] = "TARGETED_RESEARCH" if has_values else "PAUSE_UNQUALIFIED"
    report["completed_at_utc"] = now_utc()
    return report


def smoke(client=None) -> ResearchReport:
    config = load_config()
    client = client or BasisMCP()
    report = {
        "schema_version": "openbot.research-smoke.v1", "created_at_utc": now_utc(),
        "mode": "PAUSE_UNQUALIFIED", "trade_authorization": False, "new_orders_created": 0,
        "manifest_sha256": digest(MANIFEST.read_bytes()),
        "coverage": asdict(Coverage(None, None, 0, 0, {"1h": 0, "15m": 0}, 0, 0,
                                   "UNKNOWN_EXCHANGE_INVENTORY_HTTP_451")),
        "context": {"policy": "ADVISORY_NON_VETO", "btc": "UNVERIFIED", "eth": "UNVERIFIED"},
        "shortlist": [], "watches": [], "near_misses": [], "observations": [],
        "source_faults": [], "provider_status": provider_status(config),
        "limitations": ["No quiet-tail qualification", "No independent source oracle",
                        "No detectors enabled", "Earliest source availability UNKNOWN"],
    }
    try:
        if not config["providers"]["basis"]["operations"]["market_candles"]["enabled"]:
            raise ContractError("CAPABILITY_DISABLED")
        client.connect()
        data = client.call("market_candles", {"symbol": "BTCUSDT", "exchange": "binance",
                           "market": "futures", "timeframe": "1h", "bars": 3, "withDerivatives": False})
        metadata = client.http.receipts[-1]
        evidence = candle_observation(data, requested_symbol="BTCUSDT", timeframe="1h",
            received_at=metadata["received_at_utc"],
            schema_hash=digest(encode(client.tools["market_candles"]["inputSchema"]).encode()),
            response_hash=metadata["response_sha256"])
        report["observations"].append(asdict(evidence))
        report["mode"] = "TARGETED_RESEARCH"
        report["operation_status"] = "LIVE_TESTED_NARROW"
    except (ProviderError, ContractError, KeyError, TypeError, ValueError) as error:
        report["operation_status"] = "BLOCKED_OR_UNQUALIFIED"
        # Never print remote message text or exception values from arbitrary sources.
        from .screening import safe_error
        code = safe_error(error)
        report["source_faults"].append({"code": code})
    report["transport_receipts"] = client.http.receipts
    return report


def scan_live(*, qualification=False, api=None, client=None, config=None, ledger_path=None):
    """Automatic public API run; optional bounded, explicit provider qualification.

    Production broad packs stay gated. The qualification command exercises
    50+50+7 independent names, not a default top board; local history <=5 names.
    """
    from dataclasses import replace
    import math
    import time
    from .binance import OfficialResearchAPI
    from .cohorts import independent_partitions
    from .live_oracle import verify_sample
    from .method_registry import capability_coverage
    from .numerics import selected_measurements
    from .screening import (BasisScreenSource,CapabilityRegistry,PartitionEngine,
                            RequestBudget,closed_cutoff,safe_error)
    from .structures import (ResearchLedger,boundary_events,swing_references,
                             gap_lifecycle,swing_breaks,formation_candidates)
    from .transport import PublicHTTP
    started=time.monotonic();config=config or load_config();api=api or OfficialResearchAPI()
    report={'schema_version':'openbot.external-discovery.v3','environment':'CODEX_LOCAL_EXCEPTION',
        'created_at_utc':now_utc(),'operation_status':'BLOCKED_OR_UNQUALIFIED','mode':'PAUSE_UNQUALIFIED',
        'qualification_run':qualification,'trade_authorization':False,'new_orders_created':0,
        'scheduling_enabled':False,'source_faults':[],'shortlist':[],'watches':[],
        'context':{'policy':'ADVISORY_NON_VETO','context_interpretation':'LATER_WORK_PACKAGE'},
        'capability_coverage':capability_coverage(config),'packs':[],'selected_samples':[],'oracles':[],
        'coverage':{'eligible_contracts':None,'cheap_market_observed':0,'valid_remote_core_evaluated':0,
            'qualified_method_predicates_evaluated':0,'qualified_specialist_evaluated':0,
            'targeted_verified':0,'all_market_structurally_covered':False},
        'limitations':['Full CORE and all production strategy predicates remain disabled',
            'Selected local reconstruction is not market-wide structural discovery',
            'Earliest source publication unknown; historical reconstruction is not prospective nomination',
            'True profile/footprint, OI/liquidation history, sustainable Basis cadence unqualified',
            'Shortlist ranking, context interpretation and watch resumption remain later work packages']}
    inventory=None;connected=False;client=client or BasisMCP(PublicHTTP(max_requests=None),qualification=True)
    try:
        inventory=api.inventory()
        report['inventory']=inventory.report()
        report['coverage']['eligible_contracts']=inventory.report()['eligible_contracts']
        report['coverage']['inventory_seen']=len(inventory.symbols)+len(inventory.excluded)
        pulse=api.pulse(inventory)
        report['cheap_market']=pulse
        report['coverage']['cheap_market_observed']=len(pulse[0]['observations'])
        report['operation_status']='PARTIAL';report['mode']='CONTEXT_ONLY_DEGRADED'
        scan_time=now_utc();cutoffs={tf:closed_cutoff(scan_time,tf) for tf in ('1h','15m')}
        report['frozen_cutoffs']=cutoffs
        if qualification:
            cohort=independent_partitions(inventory,pulse[0],as_of=scan_time)
            report['quiet_tail']=cohort
            names=tuple(n for part in cohort['partitions'] for n in part)
        else:
            names=tuple(n for n in config['external_discovery']['observed_symbols'] if n in inventory.eligible_symbols)
            report['quiet_tail']={'status':'NOT_REQUESTED_USE_EXPLICIT_QUALIFICATION_COMMAND'}
        if inventory.mode!='VERIFIED_INVENTORY':
            raise ContractError('LIVE_INVENTORY_PARTIAL')
        # Cohort view retains the real exchange denominator in the enclosing
        # report; its source is explicitly a subset, never a new full inventory.
        selected=replace(inventory,instruments=tuple(next(i for i in inventory.instruments if i.native_symbol==n) for n in names),
                         eligible_symbols=names,mode='PARTIAL_INVENTORY',complete_source_snapshot=False)
        registry=CapabilityRegistry(config)
        budget=RequestBudget(None,retry_calls=2,interval_seconds=1)
        client.connect();connected=True
        engine=PartitionEngine(BasisScreenSource(client),budget)
        for pack in registry.packs.values():
            # Broadening is explicit qualification-only; no production promotion.
            probe=replace(pack,supported_symbols=names) if qualification else pack
            result=engine.run(selected,probe,cutoffs[pack.timeframe])
            result['exchange_eligible_denominator']=len(inventory.eligible_symbols)
            result['operating_scope']='INDEPENDENT_COHORT_QUALIFICATION_ONLY' if qualification else 'NARROW_OBSERVATION_ONLY'
            report['packs'].append(result)
        report['basis_budget']=budget.report()
        if qualification:
            members={i.native_symbol:i for i in inventory.instruments}
            young=cohort['verified_young_members'];unusual=cohort['unusual_native_spellings']
            sample=list(dict.fromkeys(['BTCUSDT','ETHUSDT',cohort['partitions'][0][0],*young[:1],*unusual[:1]]))
            if len(sample)<5:
                sample=list(dict.fromkeys([*sample,'1000PEPEUSDT',*cohort['partitions'][0]]))[:5]
            sample=[n for n in sample if n in members][:5]
            report['selected_sample_plan']={'symbols':sample,'max_symbols':5,'max_bars_per_tf':300,
                                           'purpose':'SMALL_INDEPENDENT_ORACLE_AND_EVENT_RECONSTRUCTION'}
            from .settings import ROOT
            ledger_path=ledger_path or ROOT/'work/research-metadata.sqlite'
            ledger=ResearchLedger(ledger_path)
            try:
                with ledger.writer_guard():
                    for name in sample:
                        for tf in ('1h','15m'):
                            try:
                                bars,source=api.klines(members[name],timeframe=tf,cutoff=cutoffs[tf])
                                sample_report={'source':source,'measurements':selected_measurements(bars,members[name].tick_size),
                                    'formation_candidates':formation_candidates(bars,members[name].tick_size,as_of=source['receipt']['received_at_utc']),
                                    'boundary_reconstructions':[],'gaps':gap_lifecycle(bars,members[name].tick_size,as_of=source['receipt']['received_at_utc']),
                                    'swing_breaks':swing_breaks(bars,members[name].tick_size,as_of=source['receipt']['received_at_utc'])}
                                refs=swing_references(bars,members[name].tick_size,as_of=source['receipt']['received_at_utc'])
                                for ref in refs[-4:]:
                                    ref=ledger.freeze_reference(ref)
                                    causal=boundary_events(ref,bars,as_of=source['receipt']['received_at_utc'])
                                    ledger.record(ref,causal['events'],hypotheses=causal['hypotheses'],cutoff=source['receipt']['received_at_utc'])
                                    sample_report['boundary_reconstructions'].append({'reference':ref,**causal})
                                report['selected_samples'].append(sample_report)
                                labels=(['close','high','low','volume','width','prior_high','prior_low','lag','median','quantile','atr','buy_volume','delta']
                                        if name=='BTCUSDT' else ['close','volume','width','atr'] if name=='ETHUSDT'
                                        else ['close','volume','width'])
                                oracle=verify_sample(client,bars,members[name],labels=labels)
                                report['oracles'].append(oracle)
                                if oracle['all_blueprint_formula_checks_passed']:
                                    report['coverage']['targeted_verified']+=1
                            except (ContractError,KeyError,TypeError,ValueError,IndexError) as error:
                                report['source_faults'].append({'phase':'selected_sample_or_oracle','symbol':name,'timeframe':tf,
                                    'code':safe_error(error),'failure_class':type(error).__name__})
                                if isinstance(error,ProviderError) and str(error) in {'HTTP_403','HTTP_418','HTTP_429','HTTP_451','ROUTE_DISABLED','REQUEST_BUDGET_EXHAUSTED'}:
                                    raise
                    report['event_ledger']=ledger.counts()
                    from pathlib import Path
                    report['event_ledger']['disk_bytes']=Path(ledger_path).stat().st_size
                    report['event_ledger']['storage']='work/research-metadata.sqlite'
            finally:ledger.close()
        verified_pairs=[{'native_symbol':o['native_symbol'],'timeframe':o['timeframe']}
                        for o in report['oracles'] if o['all_blueprint_formula_checks_passed']]
        report['coverage']['targeted_verified_symbol_timeframes']=verified_pairs
        report['coverage']['targeted_verified']=len({x['native_symbol'] for x in verified_pairs})
        report['mode']='TARGETED_RESEARCH' if report['selected_samples'] or not qualification else 'REMOTE_WIDE_PARTIAL'
    except (ContractError,KeyError,TypeError,ValueError,IndexError) as error:
        report['source_faults'].append({'phase':'live_run','code':safe_error(error),'failure_class':type(error).__name__})
    report['transport_receipts']=[*api.http.receipts,*client.http.receipts]
    receipts=report['transport_receipts'];durations=sorted(r['elapsed_ms'] for r in receipts)
    report['resources']={'http_requests':len(receipts),'response_bytes':sum(r.get('response_bytes') or 0 for r in receipts),
        'sum_request_elapsed_ms':sum(durations),'wall_elapsed_ms':round((time.monotonic()-started)*1000),
        'p50_ms':durations[(len(durations)-1)//2] if durations else None,
        'p95_ms':durations[math.ceil(len(durations)*.95)-1] if durations else None,
        'http_failures':sum(r.get('http_status') is None or r['http_status']>=400 for r in receipts),
        'api_cache_hits':api.http.cache_hits,'basis_charged_units':None,'sustainable_cadence':'UNQUALIFIED'}
    report['completed_at_utc']=now_utc()
    return report


def scan_market_research(*,api=None,client=None,config=None,ledger_path=None,clock=now_utc,
                         mode='LIVE',crash_hook=None,sources=None,context_prioritized=True,route_ablation=None,
                         native_review_dir=None,native_audit_config=None,native_wait_seconds=0,native_max_cards=4,progress=None,native_progress=None,job_id=None,native_identity=None,ai_research=None,offline_graph=None,live_specialists=None,checkpoint=None,runtime_remaining=None,research_exchange=None,
                         rolling_context=None,research_overview=None,operation_progress=None):
    """One on-demand read-only path: live sources → remote packs → saved research.

    Historical price precursors nominate questions independently. The protected
    audit lane and adaptive operational investigation are separate. Selected
    reconstruction cannot certify whole-market coverage or missing specialists.
    """
    import math
    import time
    from decimal import Decimal as D
    from dataclasses import asdict,replace
    from .binance import OfficialResearchAPI
    from .core import CORE,REVISION,make_pack,local_precursors
    from .context import benchmark_fact,build_context,matched_budget_study
    from .candidate_review import boundary_card,review_card,shortlist,formation_cards
    from .method_registry import capability_coverage
    from .numerics import validate_bars
    from .observations import WIDTHS
    from .persistence import RunLedger
    from .query_planner import QueryPlanner,ResearchSources,decision_questions
    from .resource_planner import DISCOVERY_TIMEFRAMES,plan_resources
    from .research import Fact,fact_id
    from .settings import ROOT,validate_config
    from .screening import BasisScreenSource,PartitionEngine,RequestBudget,closed_cutoff,safe_error,failure_diagnostic
    from .structures import Reference,swing_references,equal_level_references,boundary_events,selected_family_facts,gap_lifecycle
    from .transport import PublicHTTP
    if mode not in {'LIVE','SYNTHETIC','AUTHENTIC_REPLAY'}:raise ContractError('FACT_PROVENANCE')
    live_scope=frozenset(live_specialists or ())
    if live_scope and mode!='LIVE':raise ContractError('LIVE_SPECIALIST_SCOPE_REQUIRES_LIVE_MODE')
    if offline_graph is not None and (mode == 'LIVE' or ledger_path != ':memory:'
                                      or api is None or client is None or sources is None
                                      or native_review_dir is not None or ai_research is not None):
        raise ContractError('OFFLINE_REPLAY_SCOPE')
    if native_audit_config or (mode=='LIVE' and native_review_dir is not None):
        raise ContractError('NATIVE_AI_REQUIRES_OPENBOT_OWNER_RUNNER')
    if research_exchange is not None and (ai_research is not None or native_review_dir is not None
            or runtime_remaining is None or not job_id):
        raise ContractError('RESEARCH_COORDINATOR_SCOPE')
    if (mode=='LIVE' and research_exchange is None and ai_research is None
            and api is None and client is None and sources is None):
        from .ai_core import AIResearch
        ai_research=AIResearch()
    if type(native_max_cards) is not int or not 1<=native_max_cards<=12:raise ContractError('AGENT_INPUT_SIZE')
    if route_ablation is not None and (mode!='SYNTHETIC' or not set(route_ablation)<={'A','B','C'}):
        raise ContractError('OFFLINE_REPLAY_SCOPE')
    from .ai_core import FILE_TRANSPORT
    ordinary = research_exchange is not None
    qualification_path = ROOT/'work/d82-source-qualifications.json'
    if sources is None and ordinary and mode == 'LIVE' and qualification_path.exists():
        sources = ResearchSources.from_file(qualification_path)
    sources=sources or ResearchSources(mode=mode)
    if sources.mode!=mode:raise ContractError('SOURCE_QUALIFICATION_CONTRACT')
    wall=time.monotonic();start=clock();config=config or load_config();validate_config(config)
    implementation=implementation_revision()
    import os
    cpu_start=os.times()
    spec=config['session5'];cutoffs={tf:closed_cutoff(start,tf) for tf in ('1h','15m','4h')}
    # Retain the existing broad scope for both ordinary and native live
    # research. Archived packets and the older direct diagnostics have their
    # own two-lane price scope, with 4H available for targeted benchmarks.
    legacy_direct = mode == 'LIVE' and not ordinary and ai_research is None
    legacy_file_replay = (mode == 'SYNTHETIC' and ai_research is not None
                          and ai_research.transport == FILE_TRANSPORT)
    broad_timeframes = (('15m', '1h') if mode == 'AUTHENTIC_REPLAY' or legacy_direct or legacy_file_replay
                        else DISCOVERY_TIMEFRAMES)
    partition_size=config['external_discovery']['partition_size']
    completion=config.get('session55',{})
    recovery=config.get('recovery',{}) if mode=='LIVE' else {}
    official_limit=recovery.get('official_http_limit',20)
    # Reserve actual point/depth/context operations, then bound histories by I/O,
    # not a fixed number of coins. Retried physical calls consume the same cap.
    point_phases=2 if ai_research is not None else 1
    pending_point_reserve=2+point_phases*(2+recovery.get('targeted_depth_symbols',0))
    # Initial inventory/pulse and protected OI reads precede allocation. Reserve
    # every later depth/quote phase, including a second quote after slow depth.
    history_limit=max(1,official_limit-(4+3+pending_point_reserve)) if recovery else 10
    source_remaining = runtime_remaining
    if ordinary:
        from .research_loop import DELIVERY_RESERVE_SECONDS, PUBLICATION_RESERVE_SECONDS
        def source_remaining():
            return runtime_remaining() - DELIVERY_RESERVE_SECONDS

        history_limit = sample_symbol_limit = None
    else:
        sample_symbol_limit = max(5, history_limit // 2)
    api=api or OfficialResearchAPI(PublicHTTP(max_requests=None if ordinary else official_limit,
        runtime_remaining=source_remaining, binance_weighted=ordinary),
        max_sample_symbols=sample_symbol_limit,max_sample_calls=history_limit)
    basis_policy = None
    if ordinary and mode == 'LIVE' and client is None:
        from .settings import BASIS_FREE_DAILY_CALLS, ordinary_basis_limit
        # A per-run transport ceiling is independent of the provider's daily
        # shared account meter. Unknown charged units do not prevent dispatch.
        basis_policy = ordinary_basis_limit(default=BASIS_FREE_DAILY_CALLS)
    client=client or BasisMCP(PublicHTTP(max_requests=basis_policy,live_specialists=live_scope,
        runtime_remaining=source_remaining, basis_auth_required=ordinary and mode == 'LIVE'),
        qualification=True,session5=True,session6a=True,live_specialists=live_scope)
    basis_limit=getattr(client.http,'remaining',None)
    ledger=RunLedger(ledger_path or ROOT/'work/research-metadata.sqlite')
    report={'schema_version':'openbot.market-research.v5','environment':'CODEX_LOCAL' if mode=='LIVE' else 'OFFLINE_REPLAY_HOST','mode':mode,
        'created_at_utc':start,'frozen_cutoffs':cutoffs,'operation_status':'BLOCKED_OR_UNQUALIFIED',
        'release_status':'PARTIAL','operating_mode':'PAUSE_UNQUALIFIED','shortlist':[],'watches':[],
        'near_misses':[],'invalidations':[],'not_reviewed_budget':[],'time_gaps':[],'consumed_obstacles':[],
        'source_health':[],'packs':[],'optional_packs':[],'nominations':[],'selected_research':[],'planner':[],
        'causal_packs':[],'specialist_observations':[],'economic_observations':[],
        'llm_status':completion.get('llm_status','LLM_DISABLED_NO_APPROVED_PROVIDER'),
        'research_shortlist_version':'openbot.research-shortlist.d82.1',
        'offline_source_provenance':getattr(sources,'provenance',{}),
        'synthetic_route_ablation':route_ablation,
        'live_specialist_scope':sorted(live_scope),
        'evidence_mode':{'LIVE':'LIVE_PARTIAL','SYNTHETIC':'SYNTHETIC_TEST','AUTHENTIC_REPLAY':'AUTHENTIC_RETAINED_REPLAY'}[mode],
        'source_faults':[],'capability_revision':REVISION,'method_coverage':capability_coverage(config),
        'empty_shortlist_reason':'INSUFFICIENT_QUALIFIED_CAUSAL_SOURCE_AND_ECONOMIC_COVERAGE; NOT_NO_OPPORTUNITIES',
        'coverage':{'eligible_contracts':None,'full_core_evaluated':0,'production_remote_method_evaluated':0,
            'all_market_structurally_covered':False,'specialist_evaluated':0},
        'trade_authorization':False,'new_orders_created':0,'scheduling_enabled':False,'llm_calls':0,
        'limitations':['QUALIFIED_PRICE_PRECURSORS_ARE_NOT_COMPLETE_CORE_OR_FAMILY_DETECTORS',
            'QUOTE_RVOL_ZERO_BASELINE_IS_UNKNOWN; PARTICIPATION_IS_NOT_A_PRICE_FAMILY_GATE',
            'TRUE_PROFILE_FOOTPRINT_OI_DIRECTION_LIQUIDATIONS_UNSUPPORTED',
            'CURRENT_RECONSTRUCTION_IS_NOT_PROSPECTIVE_HISTORICAL_DISCOVERY',
            'FEES_DEPTH_SLIPPAGE_FUNDING_BOUNDS_AND_HORIZON_UNVERIFIED; NO_FAKE_READY',
            'PUBLISH_LAG_AND_SUSTAINABLE_QUOTA_UNKNOWN; SCHEDULING_DISABLED']}
    if ai_research is not None:
        report['ai_research']=ai_research.status
    ai_plans=None
    ai_decisions=None
    ai_guided_keys=set()
    report['job_id']=job_id
    report['planning_cutoffs']=dict(cutoffs)
    report['implementation_sha256']=implementation
    stage_started=wall;stage_times={};active_phase='scan_setup'
    last_completed = None
    research_evidence = research_scope = None

    def start_operation(name, **fields):
        nonlocal active_phase
        active_phase = name
        if operation_progress:
            operation_progress(name, **fields)

    def failed_research(diagnostic, at):
        prior = report.get('market_research', {})
        failure = prior.get('failure') or diagnostic.get('contract_code', 'RESEARCH_EVIDENCE_PREPARATION_FAILED')
        return {'schema_version':'openbot.market-research.d82.v1', 'run_id':job_id,
                'findings':[], 'evidence':research_evidence.index.items if research_evidence else {},
                **prior, 'as_of':at, 'state':'FAILED', 'failure':failure,
                'failure_diagnostic':prior.get('failure_diagnostic', diagnostic),
                'scope':{**(research_scope or {'acquisition_complete':None}),
                         'source_faults':list(report['source_faults'])},
                'trade_authorization':False}

    def mark_stage(name):
        nonlocal stage_started, last_completed
        last_completed = name
        current=time.monotonic();stage_times[name]=round(current-stage_started,6);stage_started=current
        if progress:progress(name,stage_times[name])
        if checkpoint and name in {'inventory_and_initial_context','basis_broad_and_causal_batches'}:
            checkpoint(name,{k:report.get(k) for k in ('inventory','identity_quarantine','coverage',
                'frozen_cutoffs','planning_cutoffs','packs','causal_packs','source_faults')})
    bundles=[];verified=[];terminals=[];facts={};cards=[];references=[];reviews=[];cached=False;history_status={}
    run_clock=_RunClock(start,report)
    def evaluation_time(*, native=False):
        run_clock.observe_receipts('BINANCE',api.http.receipts)
        run_clock.observe_receipts('BASIS',client.http.receipts)
        return run_clock.sample(clock(),native=native)
    try:
        start_operation('inventory_and_initial_context')
        with ledger.writer(start,defer_writes=True) as attempt:
            previous=ledger.latest();prior_watches={w['id']:w for w in previous['watches']} if previous else {}
            prior_active_coins=previous.get('active_coin_watchlist',()) if previous else ()
            report['consumed_obstacles']=[x for x in previous.get('consumed_obstacles',())
                if utc(x['valid_until'])>=utc(start)] if previous else []
            if previous:run_clock.observe(previous['completed_at_utc'])
            old_cutoffs=ledger.cutoffs()
            try:
                inventory=api.inventory();members={i.native_symbol:i for i in inventory.instruments}
                run_clock.observe(inventory.received_at_utc)
                ir=inventory.report();report['inventory']={k:v for k,v in ir.items() if k!='instruments'}
                report['inventory']['source_total_rows']=len(inventory.symbols)+len(inventory.excluded)
                report['coverage']['eligible_contracts']=ir['eligible_contracts']
                if inventory.mode!='VERIFIED_INVENTORY' and mode=='LIVE':raise ContractError('LIVE_INVENTORY_PARTIAL')
                if mode != 'LIVE' and not members:
                    raise ContractError('OFFLINE_INPUT_EMPTY')
                identity={n:digest(encode([i.venue,n,i.contract_type,i.quote,i.settlement,i.onboard_at_utc,
                    i.contract_multiplier,i.tick_size,i.quantity_rules]).encode()) for n,i in members.items()}
                report['inventory']['identity_hashes']=identity
                quarantined={w['native_symbol'] for w in prior_watches.values()
                    if w['native_symbol'] in identity and w['identity_hash']!=identity[w['native_symbol']]}
                old_identity=previous.get('inventory',{}).get('identity_hashes',{}) if previous else {}
                quarantined.update(n for n in identity if n in old_identity and old_identity[n]!=identity[n])
                report['identity_quarantine']=sorted(quarantined)
                # Obstacle-only frozen metadata has no watch row. Delisting or
                # changed identity must retire those references as well.
                retained_obstacles=[]
                for raw in ledger.active_references(evaluation_time()):
                    raw={**raw}
                    for field in ('lo','hi','atr','tick'):raw[field]=D(str(raw[field]))
                    raw['source_ids']=tuple(raw['source_ids'])
                    if raw['native_symbol'] not in members or raw['native_symbol'] in quarantined:
                        terminals.append((Reference(**raw),'INVALIDATED',evaluation_time()))
                    else:
                        ref=Reference(**raw)
                        if ref.kind in {'SWING_HIGH','SWING_LOW'} and not ref.dependency_ids:
                            report['archived_swing_timing_unqualified']=report.get('archived_swing_timing_unqualified',0)+1
                        else:retained_obstacles.append(ref)
                references.extend(retained_obstacles)
                pulse=api.pulse(inventory,partial=True)
                report['source_health']=[{**{k:v for k,v in p.items() if k!='observations'},
                    'accepted':len(p['observations']),'eligible':len(members)} for p in pulse]
                mark_stage('inventory_and_initial_context')
                start_operation('basis_handshake_and_resource_plan')
                report['operation_status']='PARTIAL';report['operating_mode']='REMOTE_WIDE_PARTIAL'
                key=digest(encode([cutoffs,identity,spec,completion,recovery,mode,sources.certificates,
                    sources.nominations,sources.selected_inputs,route_ablation,context_prioritized,implementation,ai_research is not None]).encode())
                # Fresh official access/identity is mandatory even for unchanged
                # bars. Reuse preserves first knowledge and original receipts.
                previous_reusable=(previous and previous.get('numeric_cache_available',True)
                    and {p['timeframe'] for p in previous.get('packs',())}==set(broad_timeframes)
                    and previous.get('cache_reusable') is True)
                if (ai_research is None and research_exchange is None and previous_reusable and previous.get('cache_key')==key
                        and 0<=(utc(clock())-utc(previous['completed_at_utc'])).total_seconds()<spec['cache_ttl_seconds']):
                    cached=True
                    fresh={k:report[k] for k in ('inventory','source_health','created_at_utc','job_id')}
                    report=previous;report.update(fresh);report['reuse']={'status':'UNCHANGED_CLOSED_BARS',
                        'original_snapshot':previous.get('reuse',{}).get('original_snapshot',previous['run_key']),
                        'original_evidence_cutoffs':cutoffs,
                        'fresh_remote_requests':0,'retained_partial_failures_are_not_retried_until_cache_expiry':True}
                    report['llm_calls']=0
                    selected_names=set(report.get('current_economics',{}))
                    report['current_economics']={n:[o for p in pulse if p['kind'] in {'book','premium'}
                        for o in p['observations'] if o['native_symbol']==n] for n in selected_names}
                    report['reuse']['closed_bar_review_recomputed']=False
                    # No fresh READY assertion may inherit cached execution facts.
                    unchanged_quote_hashes={o['source_response_sha256'] for p in pulse if p['kind']=='book'
                        for o in p['observations']}
                    same_source_admission=(utc(start)==utc(previous['completed_at_utc']) and all(
                        f['response_hash'] in unchanged_quote_hashes for packet in report.get('handoff_export',{}).get('research_handoffs',())
                        for f in packet['evidence'].values() if f['measurement']=='RESEARCH_PRICE'))
                    if report['shortlist']:
                        from .admission_facts import refresh_cached
                        cards,facts,references,refresh_faults,consumed=refresh_cached(report['handoff_export'],api,pulse,
                            members,completion['economics'],clock=evaluation_time,sources=sources,
                            refresh=not same_source_admission)
                        for observation in consumed:
                            observation['identity_hash']=identity[observation['native_symbol']]
                            if not any(x['fact']['id']==observation['fact']['id'] for x in report['consumed_obstacles']):
                                report['consumed_obstacles'].append(observation)
                        report['source_faults'].extend(refresh_faults)
                        fresh_reviews=[review_card(c,facts,[r for r in references if r.native_symbol==c.native_symbol],
                            as_of=evaluation_time()) for c in cards]
                        reviews=fresh_reviews
                        refreshed=shortlist(fresh_reviews,coverage=report['coverage'])
                        report['shortlist']=refreshed['shortlist']
                        for r in fresh_reviews:
                            if r['stage'] not in {'READY_FOR_DEEP','FAST_WITH_ROOM','CONDITIONAL_FOR_DEEP'}:
                                report['near_misses'].append({**r,'admission_reason':'CACHED_ADMISSION_REASSESSED_WITH_CURRENT_POINT_SOURCES'})
                                if r['stage']=='LATE':report.setdefault('late',[]).append(r)
                        report['empty_shortlist_reason']=refreshed['empty_shortlist_reason']
                        report['reuse']['admission_revalidated_from_frozen_export']=True
                        report['reuse']['closed_history_replayed']=False
                    research_export=report.get('conditional_research_export',{})
                    if recovery and research_export.get('research_handoffs'):
                        from .handoff import decode_export
                        from .admission_facts import refresh_selected
                        saved=decode_export(research_export)
                        strict_cards={c.id:c for c in cards}
                        research_cards=[c for c,_,_ in saved if c.id not in strict_cards]
                        for _,own,_ in saved:
                            for i,f in own.items():facts.setdefault(i,f)
                        references=list({r.id:r for r in [*references,*(r for _,_,refs in saved for r in refs)]}.values())
                        at=evaluation_time()
                        if not same_source_admission and research_cards:
                            research_cards,depths,point_faults,at=refresh_selected(
                                research_cards,facts,references,api,inventory,completion['economics'],
                                clock=evaluation_time,max_depth=recovery['targeted_depth_symbols'])
                            report['source_faults'].extend(point_faults)
                        cards=[*strict_cards.values(),*research_cards]
                        reviews=[review_card(c,facts,[r for r in references if r.native_symbol==c.native_symbol],as_of=at) for c in cards]
                        report['reuse']['conditional_research_revalidated']=True
                else:
                    report['cache_key']=key
                    for scope,old in old_cutoffs.items():
                        tf=scope.rsplit(':',1)[-1]
                        if tf not in cutoffs:continue
                        delta=int((utc(cutoffs[tf])-utc(old['cutoff'])).total_seconds())
                        if delta>WIDTHS[tf]:
                            report['time_gaps'].append({'status':'GAP_UNOBSERVED','scope':scope,
                                'after':old['cutoff'],'before_current':cutoffs[tf],
                                'missed_closes':delta//WIDTHS[tf]-1,'symbols':old['symbols'],
                                'last_verified_run':old['run_key'],'reason':'NO_QUALIFIED_HISTORICAL_REMOTE_REPLAY',
                                'current_reconstruction_repairs_prospective_gap':False})
                    for w in prior_watches.values():
                        tf=w['timeframe'];last=w.get('last_verified_cutoff') or w.get('review',{}).get('event_window',[None,None])[1]
                        if last and (utc(cutoffs[tf])-utc(last)).total_seconds()>WIDTHS[tf]:
                            report['time_gaps'].append({'status':'GAP_UNOBSERVED','scope':'WATCH:'+w['id'],
                                'timeframe':tf,
                                'after':last,'before_current':cutoffs[tf],'symbols':[w['native_symbol']],
                                'last_viable_reference':w['reference'],
                                'reason':'CURRENT_PRICE_RECONSTRUCTION_CANNOT_PROVE_TIMELY_HISTORICAL_ACTIONABILITY',
                                'current_reconstruction_repairs_prospective_gap':False})
                    for gap in report['time_gaps']:
                        if sources.covered_gap(gap):
                            gap.update(status='HISTORY_INTERVAL_RECONSTRUCTED',
                                reason='QUALIFIED_CONTIGUOUS_SELECTED_SOURCE_HISTORY; NOT_PAST_READY_DISCOVERY',
                                historical_actionability_certified=False)
                    from .pack_contracts import contracts as pack_contracts
                    screen_inventory=inventory
                    if recovery:
                        from .audit import broad_order
                        tickers={o['native_symbol']:o for p in pulse if p['kind']=='ticker' for o in p['observations']}
                        ordered,report['broad_partition_policy']=broad_order(inventory.symbols,tickers,cutoffs['15m'],
                            active_watches=[w['native_symbol'] for w in previous.get('active_coin_watchlist',())] if previous else ())
                        screen_inventory=replace(inventory,instruments=tuple(members[n] for n in ordered))
                    basis_unavailable=None
                    authentication = ('CONFIGURED_KEY_REQUIRED' if ordinary and mode == 'LIVE' else
                                      'OFFLINE_FIXTURE' if ordinary else provider_status(config)['basis_authentication_mode'])
                    report['basis_authentication']={'mode':authentication,
                        'server_account_or_quota_verified':False}
                    try:
                        client.connect()
                    except (ContractError,OSError,KeyError,TypeError,ValueError) as e:
                        basis_unavailable=safe_error(e)
                        fault = {'phase':'basis_connect','code':basis_unavailable}
                        if ordinary:
                            fault['diagnostic'] = failure_diagnostic(e, 'SOURCE_ACCESS', 'basis_connect')
                        report['source_faults'].append(fault)
                    source_schema=getattr(client,'tools',{}).get('screener_run',{}).get('inputSchema')
                    schema_hash=digest(encode(source_schema).encode()) if source_schema is not None else None
                    legacy_schema_qualified=(mode!='LIVE' or bool(schema_hash)
                                             and schema_hash==completion.get('screen_schema_sha256'))
                    pack_specs=pack_contracts()
                    def pack_members(pid):
                        p=pack_specs[pid];tf=p['timeframe'];at=evaluation_time()
                        contract_hash=digest(encode(p).encode())
                        return tuple(n for n in screen_inventory.eligible_symbols if sources.qualified_pack(
                            pid,n,tf,cutoffs[tf],as_of=at,schema_hash=schema_hash,contract_hash=contract_hash))
                    pack_hashes = {pid:digest(encode(p).encode()) for pid,p in pack_specs.items()}
                    if ordinary:
                        from .research_evidence import BROAD_FIELDS, qualify_screen_reading

                        def qualified_column(pid, symbol, tf, cutoff, field, at):
                            return sources.qualified_pack_column(pid, symbol, tf, cutoff, field,
                                as_of=at, schema_hash=schema_hash, contract_hash=pack_hashes[pid])

                        def promote_registered(pid, observation):
                            if qualified_column(pid, observation['instrument']['native_symbol'],
                                    observation['timeframe'], observation['window_end_utc'],
                                    observation['measurement_id'], evaluation_time()):
                                return qualify_screen_reading(observation)
                            return observation
                    qualified_members={pid:pack_members(pid) for pid,p in pack_specs.items()
                        if p.get('timeframe') in broad_timeframes}
                    qualified_packs={pid for pid,scope in qualified_members.items() if scope and set(scope)==set(members)}
                    report['resource_plan']=plan_resources(screen_inventory.symbols,cap=None,partition_size=partition_size,
                        basis_transport_limit=basis_limit,timeframes=broad_timeframes,
                        qualified_packs=qualified_packs,samples=getattr(sources,'retained_receipts',()),
                        fallback_qualified=legacy_schema_qualified,
                        selected_history_budget={'symbols':getattr(api,'max_sample_symbols',sample_symbol_limit),
                            'calls':getattr(api,'max_sample_calls',history_limit),'bars_per_call':300} if recovery else None,
                        selected_depth_max_calls=recovery.get('targeted_depth_symbols',2))
                    mark_stage('basis_handshake_and_resource_plan')
                    start_operation('remote_broad_acquisition')
                    point_samples=[r['elapsed_ms']/1000 for r in api.http.receipts
                        if isinstance(r.get('elapsed_ms'),(int,float)) and r['elapsed_ms']>=0]
                    point_reserve_seconds=(pending_point_reserve*sum(point_samples)/len(point_samples)
                                           if point_samples else 0)
                    def acquisition_remaining():
                        return source_remaining()-point_reserve_seconds
                    budget=RequestBudget(None,retry_calls=2,
                        interval_seconds=0 if mode!='LIVE' else 1,
                        max_elapsed_seconds=max(0,acquisition_remaining()) if runtime_remaining else None,
                        runtime_remaining=acquisition_remaining if runtime_remaining else None)
                    screen_source=sources.screen_source or BasisScreenSource(client)
                    def basis_transport_remaining():
                        return client.http.remaining
                    transport_remaining = (basis_transport_remaining if
                        getattr(client.http, 'remaining', None) is not None else None)
                    engine=PartitionEngine(screen_source,budget,partition_size=partition_size,
                        deferred_tool_recovery=True,transient_recovery=bool(recovery),
                        unavailable_reason=basis_unavailable,anchor_first_response=bool(recovery) and not any(qualified_members.values()),
                        transport_remaining=transport_remaining,
                        minimum_anchor_cutoff=previous.get('frozen_cutoffs',{}).get('15m')
                            if previous and previous.get('selected_research') else None)
                    from .remote_structure import scan_registered,BITS,oracle_masks
                    from .pack_contracts import make_remote_pack
                    causal_enabled=(completion.get('enabled') and schema_hash is not None
                        and schema_hash==completion['screen_schema_sha256'])
                    route_stops={'HTTP_403','HTTP_451','HTTP_418','HTTP_429','ROUTE_DISABLED','PROVIDER_BUSY_COOLDOWN'}
                    report['basis_schedule']={'phases':['INTERLEAVED_BROAD_PRICE','CAUSAL_1H',
                        'QUALIFIED_REGISTERED','OPTIONAL_PARTICIPATION'],
                        'physical_http_limit':basis_limit,'final_point_reserve_estimate_seconds':point_reserve_seconds}
                    def scan_causal():
                        if not causal_enabled:
                            report['causal_status']='SOURCE_SCHEMA_NOT_ATTESTED; NO_CAUSAL_PROMOTION'
                            return
                        remaining = basis_transport_remaining() if transport_remaining else None
                        # Both price intervals have consumed their protected pass.
                        # Finite partition membership and bounded retries stop the
                        # work; only an actual configured transport limit applies.
                        ceiling = max(0, remaining) if remaining is not None else None
                        method_budget=RequestBudget(max(1,ceiling) if ceiling is not None else None,
                            retry_calls=min(completion['method_recovery_requests'],ceiling)
                                if ceiling is not None else completion['method_recovery_requests'],
                            interval_seconds=budget.interval,
                            max_elapsed_seconds=max(0,acquisition_remaining()) if runtime_remaining else None,
                            runtime_remaining=acquisition_remaining if runtime_remaining else None)
                        method_budget.last_started=budget.last_started
                        block=basis_unavailable or (budget.stopped_reason if budget.stopped_reason in route_stops else None)
                        method_engine=PartitionEngine(screen_source,method_budget,partition_size=partition_size,deferred_tool_recovery=True,
                            transient_recovery=bool(recovery),
                            unavailable_reason=block or ('REQUEST_BUDGET_EXHAUSTED' if ceiling == 0 else None),
                            transport_remaining=transport_remaining)
                        for timeframe in completion['causal_timeframes']:
                            cp=scan_registered(method_engine,screen_inventory,timeframe,cutoffs[timeframe],
                                completion['qualified_bits'])
                            report['causal_packs'].append(cp)
                            if cp['evaluated_symbols']:
                                verified.append(('METHOD_STRUCTURE:'+timeframe,cutoffs[timeframe],
                                    tuple(cp['evaluated_symbols'])))
                        if method_budget.last_started is not None:
                            budget.last_started=method_budget.last_started
                        if method_budget.stopped_reason in route_stops:
                            budget.stop(method_budget.stopped_reason)
                        report['causal_budget']={**method_budget.report(),'screen_request_limit':ceiling}
                    selected={};benchmark_ids=[]
                    acquired_histories={}
                    investigation_started=time.monotonic();history_costs=[]
                    def fetch_selected(names, requested_tf=None):
                        for n in names:
                            if n not in members:continue
                            if requested_tf is not None:
                                timeframes=(requested_tf,)
                            elif n in {'BTCUSDT','ETHUSDT'}:
                                timeframes=('1h','15m','4h')
                            else:
                                timeframes=tuple(dict.fromkeys((*(
                                    tf for tf in broad_timeframes if (n,tf) in union),*broad_timeframes)))
                            timeframes=tuple(tf for tf in timeframes if (n,tf) not in history_status)
                            for tf in timeframes:
                                history_status[n,tf]={'selected':True,'attempted':False,'responded':False,
                                    'accepted':False,'evaluation_completed':False,'status':'NOT_EVALUATED',
                                    'cutoff':cutoffs[tf]}
                            if n in quarantined:
                                report['source_faults'].append({'phase':'contract_identity','symbol':n,'code':'CONTRACT_IDENTITY_CHANGED'})
                                continue
                            for tf in timeframes:
                                entry=history_status[n,tf]
                                elapsed=time.monotonic()-investigation_started
                                estimate=sum(history_costs)/len(history_costs) if history_costs else 1
                                defer=None
                                if runtime_remaining and acquisition_remaining()<=estimate:
                                    defer='ABSOLUTE_RUNTIME_LIMIT'
                                if recovery and not ordinary and not defer:
                                    if (api.sample_calls>=getattr(api,'max_sample_calls',history_limit)
                                            or len(api.http.receipts)>=official_limit-pending_point_reserve):
                                        defer='SELECTED_SAMPLE_BUDGET_EXHAUSTED'
                                if defer:
                                    entry.update(status='DEFERRED',reason=defer)
                                    report.setdefault('investigation_deferred',[]).append({'native_symbol':n,'timeframe':tf,
                                        'reason':defer,'elapsed_seconds':elapsed,'estimated_next_history_seconds':estimate})
                                    continue
                                fetched_at=time.monotonic()
                                first_receipt=len(api.http.receipts)
                                cache_hits=getattr(api.http,'cache_hits',0)
                                try:
                                    bars,source=api.klines(members[n],timeframe=tf,cutoff=cutoffs[tf])
                                    reused=getattr(api.http,'cache_hits',0)>cache_hits
                                    entry.update(attempted=not reused,responded=True,cache_reused=reused)
                                    validate_bars(bars,cutoff=cutoffs[tf],require_current=True)
                                    receipt=source['receipt']
                                    if (bars[0].native_symbol!=n or bars[0].timeframe!=tf
                                            or source['native_symbol']!=n or source['timeframe']!=tf
                                            or utc(source['cutoff'])!=utc(cutoffs[tf])
                                            or source['source_response_sha256']!=receipt['response_sha256']):
                                        raise ContractError('ORACLE_SOURCE_IDENTITY')
                                    run_clock.observe(receipt['received_at_utc'])
                                    entry.update(accepted=True,status='VALIDATED',bars=len(bars),
                                        coverage_obtained=len(bars)>=34,
                                        source_response_sha256=source['source_response_sha256'])
                                    selected[n,tf]=(bars,source)
                                    if len(bars)<34:
                                        entry.update(status='INCOMPLETE_HISTORY',reason='INSUFFICIENT_HISTORY')
                                    if len(bars)>=17 and n in {'BTCUSDT','ETHUSDT'} and tf in {'1h','4h'}:
                                        f=benchmark_fact(bars,members[n],as_of=evaluation_time(),mode=mode,qualification='QUALIFIED')
                                        facts[f.id]=f;benchmark_ids.append(f.id)
                                except (ContractError,OSError,KeyError,ValueError,TypeError) as e:
                                    code=safe_error(e);receipts=api.http.receipts[first_receipt:]
                                    entry.update(attempted=entry['attempted'] or bool(receipts),
                                        responded=entry['responded'] or any(r.get('http_status') is not None for r in receipts),
                                        status='FAILED',reason=code)
                                    report['source_faults'].append({'phase':'targeted_history','symbol':n,'timeframe':tf,'code':code})
                                    if code in {'ROUTE_DISABLED','SELECTED_SAMPLE_BUDGET_EXHAUSTED','REQUEST_BUDGET_EXHAUSTED'} and not entry['attempted']:
                                        entry['status']='DEFERRED'
                                finally:
                                    if entry['attempted']:history_costs.append(time.monotonic()-fetched_at)
                    rows_by_tf={}
                    legacy_columns=tuple(c for c in spec['qualified_price_columns'] if c!='quote_rvol32')
                    price_packs=[]
                    for tf in broad_timeframes:
                        pid='CORE_'+tf.upper()
                        scope=qualified_members.get(pid,())
                        if ordinary and mode == 'LIVE':
                            # A native window answers every missing essential field together.
                            # Use a Basis core partition where its certified columns can
                            # replace that window. Response omissions still get native repair.
                            at = evaluation_time()
                            remote_scope = tuple(n for n in scope if n not in quarantined and all(
                                qualified_column(pid, n, tf, cutoffs[tf], field, at)
                                for field in BROAD_FIELDS))
                            price_packs.append(make_remote_pack(pid, remote_scope))
                        elif pid in qualified_packs or (ordinary and scope) or (tf=='4h' and scope):
                            price_packs.append(make_remote_pack(pid,scope))
                        else:
                            # Synthetic archives contain independent 4H source
                            # windows. Recompute them through the fixture screen
                            # without treating the live Basis 4H path as qualified.
                            can_screen = tf != '4h' or (mode == 'SYNTHETIC' and offline_graph is not None)
                            scope = inventory.eligible_symbols if can_screen and legacy_schema_qualified else ()
                            price_packs.append(make_pack(tf,scope,legacy_columns))
                    eligible=set(inventory.eligible_symbols)
                    local_names=[n for n in screen_inventory.symbols if n in eligible
                                 and n not in {'BTCUSDT','ETHUSDT'} and n not in quarantined][:spec['max_targeted_alt_symbols']]
                    def reserve_unqualified_interval():
                        if {basis_unavailable,budget.stopped_reason}&route_stops:return
                        for n in local_names:
                            for pack in price_packs:
                                if not pack.supported_symbols:fetch_selected((n,),pack.timeframe)
                    price_results=engine.run_interleaved(screen_inventory,price_packs,cutoffs,
                        after_first_round=None if ordinary else reserve_unqualified_interval)

                    def include_observation(rows,o):
                        n=o['instrument']['native_symbol'];field=o['measurement_id']
                        r=rows.setdefault(n,{'values':{},'evidence_ids':[],'fields':{},
                            'source_hashes':[],'received_at':o['received_at_utc'],'closed_close':o['source_closed_close']})
                        r['values'][field]=o['value']
                        r['fields'][field]={k:v for k,v in o.items() if k not in {'instrument','measurement_id','value'}}
                        r['evidence_ids'].append(o['id'])
                        r['received_at']=max((r['received_at'],o['received_at_utc']),key=utc)
                        if o['source_response_hash'] not in r['source_hashes']:r['source_hashes'].append(o['source_response_hash'])

                    for pack in price_packs:
                        tf=pack.timeframe
                        price_columns=[c[0] for c in pack.columns]
                        result=price_results[tf];rows={}
                        if result.get('snapshot_anchor'):
                            anchor=result['snapshot_anchor']
                            report['snapshot_policy']=anchor
                            # No observation/history has been admitted before
                            # this first partition. Never rebase an existing run.
                            report['cache_key']=digest(encode([cutoffs,identity,spec,completion,recovery,mode,sources.certificates,
                                sources.nominations,sources.selected_inputs,route_ablation,context_prioritized,implementation,ai_research is not None]).encode())
                        for o in result.pop('observations'):
                            if ordinary and pack.id in qualified_members:
                                o = promote_registered(pack.id, o)
                            include_observation(rows,o)
                        for n,r in rows.items():
                            # One cited row binds every exported column to the
                            # same partition/formula/window; don't persist 15
                            # redundant random hashes per symbol per snapshot.
                            r['evidence_ids']=[digest(encode([n,pack.formula_hash,cutoffs[tf],
                                sorted(r['values']),r['source_hashes']]).encode())]
                        result['evidence_id_scope']='EXACT_SYMBOL_ROW; AVAILABLE_COLUMNS; SOURCE_HASH_AND_PACK_HASH'
                        result['measurements']=rows;result['column_ids']=price_columns;result['pack_id']=pack.id
                        registered=pack.id in pack_specs
                        result['source_id']='BASIS'
                        result['operating_scope']=('REGISTERED_SCALAR_SCOPE; NOT_FULL_METHODS' if registered else
                            'UNQUALIFIED_REMOTE_TIMEFRAME' if not pack.supported_symbols else
                            'QUALIFIED_SAMPLED_PRICE_PRECURSORS; NOT_FULL_CORE_OR_METHODS')
                        result['numerical_qualification']=({'scope':'REGISTERED_EXACT_SCOPE' if registered else 'NOT_QUALIFIED'}
                            if tf=='4h' or registered else {'scope':'SELECTED_SOURCE_ORACLE; NOT_EVERY_SYMBOL_HISTORY',
                            'evidence':spec['qualification_evidence'],'sha256':spec['qualification_sha256']}
                            )
                        result['requested']=len(result['requested_symbols']);result['evaluated']=len(result['evaluated_symbols'])
                        result['returned']=len(result['returned_symbols']);result['missing']=len(result['missing_symbols'])
                        result['failed']=len(result.get('requested_failed_symbols',result['failed_symbols']))
                        result['unsupported']=len(result.get('unsupported_symbols',()))
                        result['not_requested']=len(result.get('not_requested_symbols',()))
                        result['dispatched']=len(result.get('dispatched_symbols',result['requested_symbols']))
                        result['logical_requested']=len(result.get('logical_requested_symbols',result['requested_symbols']))
                        result['deferred']=len(result.get('deferred_symbols',()))
                        result['not_evaluated']=len(eligible-set(result['evaluated_symbols']))
                        result['time_accepted']=len(result.get('time_accepted_symbols',result['evaluated_symbols']))
                        result['selected_for_current_screen_count']=len(result.get('selected_for_current_screen',inventory.symbols))
                        result['rejected_after_cutoff_count']=len(result.get('rejected_after_cutoff',()))
                        result['column_units']={c[0]:c[2] for c in pack.columns}
                        report['packs'].append(result);rows_by_tf[tf]=rows
                        if result['evaluated_symbols']:verified.append(('PRICE_PRECURSORS:'+tf,cutoffs[tf],
                            tuple(result['evaluated_symbols'])))

                    if ordinary:
                        from .family_engine import DISCOVERY_HISTORY_BARS
                        from .research_evidence import qualified_reading
                        for tf in broad_timeframes:
                            pid = 'PARTICIPATION_'+tf.upper()
                            scope = qualified_members.get(pid, ())
                            if mode == 'LIVE':
                                # Native windows already contain quote volume. Only ask Basis
                                # for participation where a remote core row needs no native repair.
                                scope = tuple(n for n in scope if all(qualified_reading(
                                    rows_by_tf[tf].get(n, {}).get('fields', {}).get(field, {}))
                                    for field in BROAD_FIELDS))
                            if not scope:
                                continue
                            optional = engine.run(screen_inventory,make_remote_pack(pid,scope),cutoffs[tf])
                            for observation in optional.pop('observations'):
                                include_observation(rows_by_tf[tf],promote_registered(pid,observation))
                            report['optional_packs'].append(optional)
                        # Close gaps across all independent lanes before doing
                        # work on particular cases. Keep qualified windows
                        # run-local for chronology and exact later questions.
                        timeframes = tuple(broad_timeframes)
                        costs = []
                        if mode == 'LIVE':
                            fetch_selected(('BTCUSDT','ETHUSDT'))
                        complement = report['broad_complement'] = {}
                        history_work = report['broad_history_acquisition'] = {
                            'source_reads':0, 'selected_window_reuses':0,
                            'scalar_only_bars':0, 'requested_bars':0, 'returned_bars':0}
                        total = sum(n not in quarantined for n in screen_inventory.symbols) * len(timeframes)
                        start_operation('binance_broad_acquisition', processed_contract_timeframes=0, total_contract_timeframes=total)
                        visited = 0
                        for n in screen_inventory.symbols:
                            if n in quarantined:
                                continue
                            for tf in timeframes:
                                if operation_progress and visited and visited % 50 == 0:
                                    start_operation('binance_broad_acquisition', processed_contract_timeframes=visited, total_contract_timeframes=total)
                                visited += 1
                                rows = rows_by_tf[tf]
                                scoped = rows.get(n, {}).get('fields', {})
                                missing = [f for f in BROAD_FIELDS if not qualified_reading(scoped.get(f, {}))]
                                if not qualified_reading(scoped.get('quote_rvol32', {})):
                                    missing.append('quote_rvol32')
                                if not missing:
                                    continue
                                estimate = sum(costs)/len(costs) if costs else 1.0
                                if runtime_remaining() <= PUBLICATION_RESERVE_SECONDS + 120 + max(1, estimate):
                                    complement[f'{n}/{tf}'] = 'DEFERRED_FOR_INVESTIGATION_AND_FINALIZATION'
                                    continue
                                route_started = time.monotonic()
                                try:
                                    count = max(CORE[f].history for f in missing)
                                    previous = selected.get((n, tf))
                                    requested = max(count, DISCOVERY_HISTORY_BARS)
                                    if previous and (len(previous[0]) >= requested or
                                                     previous[1].get('requested_bars', 0) >= requested):
                                        bars, source = previous
                                        scalar_bars = bars
                                        history_work['selected_window_reuses'] += 1
                                    else:
                                        history_work['source_reads'] += 1
                                        history_work['scalar_only_bars'] += count
                                        history_work['requested_bars'] += requested
                                        bars, source = api.klines(members[n], timeframe=tf, cutoff=cutoffs[tf], bars=requested)
                                        history_work['returned_bars'] += len(bars)
                                        # Keep the previous scalar calculation window and seed.
                                        scalar_bars = bars[-count:]
                                    validate_bars(bars, cutoff=cutoffs[tf], require_current=True)
                                    receipt = source['receipt']
                                    if (bars[0].native_symbol != n or bars[0].timeframe != tf
                                            or source['native_symbol'] != n or source['timeframe'] != tf
                                            or utc(source['cutoff']) != utc(cutoffs[tf])
                                            or source['source_response_sha256'] != receipt['response_sha256']):
                                        raise ContractError('ORACLE_SOURCE_IDENTITY')
                                    run_clock.observe(receipt['received_at_utc'])
                                    acquired_histories[n,tf]=(bars,source)
                                    for observation in local_precursors(scalar_bars, members[n], source, missing):
                                        field = observation['measurement_id']
                                        if observation['complete'] or field not in scoped:
                                            if field in scoped:
                                                report.setdefault('overridden_provider_readings',[]).append({
                                                    **scoped[field],'instrument':asdict(members[n]),
                                                    'measurement_id':field,'value':rows[n]['values'][field]})
                                            include_observation(rows, observation)
                                    complement[f'{n}/{tf}'] = 'OBSERVED'
                                except (ContractError, OSError, KeyError, ValueError, TypeError) as error:
                                    complement[f'{n}/{tf}'] = safe_error(error)
                                finally:
                                    costs.append(time.monotonic() - route_started)
                        start_operation('binance_broad_acquisition', processed_contract_timeframes=visited, total_contract_timeframes=total)
                    # A qualified selected candle source can answer missing scalar
                    # questions on a protected sample, without repeating valid
                    # Basis measurements or claiming broad provider qualification.
                    if not ordinary and mode!='AUTHENTIC_REPLAY' and not ({basis_unavailable,budget.stopped_reason}&route_stops):
                        for n in local_names:
                            for pack in price_packs:
                                tf=pack.timeframe;rows=rows_by_tf[tf]
                                if pack.id in pack_specs:continue
                                missing=tuple(f for f in legacy_columns if rows.get(n,{}).get('values',{}).get(f) is None)
                                if not missing or (n in rows and (n,tf) not in selected):continue
                                fetch_selected((n,),tf)
                                if (n,tf) not in selected:continue
                                bars,source=selected[n,tf]
                                for o in local_precursors(bars,members[n],source,missing):
                                    include_observation(rows,o)
                    for result in report['packs']:
                        tf=result['timeframe'];rows=rows_by_tf[tf]
                        result['local_complement_symbols']=[n for n,r in rows.items() if any(
                            o.get('provider')=='binance' and o.get('complete') for o in r['fields'].values())]
                        result['local_complement_requests']={n:history_status[n,tf] for n in local_names
                            if (n,tf) in history_status}
                        if result['local_complement_symbols'] and not result['requested_symbols']:
                            result.update(source_id='OFFICIAL_BINANCE_SELECTED_CANDLES',
                                operating_scope=('BROAD_CLOSED_WINDOW; NO_SUFFICIENT_REMOTE_SCOPE' if ordinary
                                                 else 'LOCAL_COMPLEMENT_SAMPLE; REMOTE_UNQUALIFIED'))
                        if ordinary:
                            result['column_units']['quote_rvol32'] = CORE['quote_rvol32'].units
                        from .screening import field_coverage
                        result['per_formula']=field_coverage(result,inventory.eligible_symbols)
                        result['complete_output_symbols']=[n for n,r in rows.items() if all(
                            r['values'].get(f) is not None for f in result['column_ids'])]
                        result['complete_analytical_pack_symbols']=[n for n in result['complete_output_symbols']
                            if all(rows[n]['fields'][f].get('complete') is True for f in result['column_ids'])]
                        result['complete_instrument_evaluations']=0
                    report['basis_schedule']['core_price_before_optional'] = {
                        pack['timeframe']: {key: pack[key] for key in ('dispatched', 'evaluated', 'deferred')}
                        for pack in report['packs']}
                    report['basis_schedule']['http_used_before_optional'] = len(client.http.receipts)
                    if not ordinary:
                        scan_causal()
                    registered_results=[]
                    for pid in sorted(qualified_packs):
                        if pid.startswith(('CORE_','PARTICIPATION_')):continue
                        if ordinary and pack_specs[pid].get('timeframe') not in broad_timeframes:continue
                        pack=make_remote_pack(pid,inventory.eligible_symbols)
                        registered=engine.run(screen_inventory,pack,cutoffs[pack.timeframe])
                        registered_results.extend((pid,promote_registered(pid,o) if ordinary else o)
                                                  for o in registered.pop('observations'))
                        registered['qualification']='EXACT_REGISTERED_SOURCE_SCOPE; PRECURSOR_NOT_FULL_FORMATION'
                        report['optional_packs'].append(registered)
                    # Run mandatory price packs before optional participation.
                    # Optional participation faults and budget omissions cannot
                    # erase price rows or starve the second timeframe.
                    if not ordinary and 'quote_rvol32' in spec['qualified_price_columns']:
                        for tf in broad_timeframes:
                            pid='PARTICIPATION_'+tf.upper()
                            if qualified_members.get(pid):
                                participation=make_remote_pack(pid,qualified_members[pid])
                            elif tf=='4h' or not legacy_schema_qualified:continue
                            else:participation=make_pack(tf,inventory.eligible_symbols,('quote_rvol32',))
                            optional=engine.run(screen_inventory,participation,cutoffs[tf])
                            values=optional.pop('observations');rows=rows_by_tf[tf]
                            for o in values:
                                n=o['instrument']['native_symbol']
                                include_observation(rows,o)
                            optional['isolation']='OPTIONAL_ONLY; NEVER_INTERSECTS_PRICE_EVALUABILITY'
                            report['optional_packs'].append(optional)
                            parent=next(p for p in report['packs'] if p['timeframe']==tf)
                            parent['per_formula']['quote_rvol32']={'eligible':len(members),
                                'requested':len(optional['requested_symbols']),
                                'evaluated':sum(o['value'] is not None for o in values),
                                'returned':len(optional['returned_symbols']),
                                'failed':len(optional['failed_symbols']),'missing':len(optional['missing_symbols']),
                                'not_requested':len(optional.get('not_requested_symbols',())),
                                'unavailable':sum(o['value'] is None for o in values),'units':'QUOTE_VOLUME_RATIO',
                                'scope':'SEPARATE_OPTIONAL_PARTICIPATION_PACK'}
                    report['broad_budget']=budget.report()
                    # Precursor coverage never certifies full instrument analysis.
                    report['coverage']['full_core_evaluated']=0
                    mark_stage('basis_broad_and_causal_batches')
                    start_operation('prepare_research_evidence')
                    # Synchronized remote returns become breadth; rolling 24h
                    # tickers remain only turnover/economics/exception sources.
                    return_ids=[]
                    for n,r in rows_by_tf['1h'].items():
                        if not r['values'].get('progress16'):continue
                        if ordinary and not qualified_reading(r['fields'].get('progress16', {})):
                            continue
                        if ordinary:
                            reading = r['fields']['progress16']
                            received = reading['received_at_utc']
                            origin = reading['source_scope']
                            response_hash = reading['source_response_hash']
                        else:
                            received = r['received_at']
                            origin = 'BASIS_SAMPLED_QUALIFIED_PRICE'
                            response_hash = r['source_hashes'][0]
                        f=Fact(fact_id(n,cutoffs['1h'],'RETURN16'),members[n],'CLOSED_LOG_RETURN_16',
                            D(str(r['values']['progress16'])).ln(),'LOG_RETURN','1h',cutoffs['1h'],
                            received,received,received,origin,response_hash,'EXACT_REPORTED',True,'QUALIFIED',mode,7200)
                        facts[f.id]=f;return_ids.append(f.id)
                    union={}
                    def nominate(n,tf,route,families,question):
                        if route_ablation is not None and route[0] not in route_ablation:return
                        k=(n,tf);r=rows_by_tf.get(tf,{}).get(n)
                        x=union.setdefault(k,{'native_symbol':n,'timeframe':tf,'routes':[], 'families':[],
                            'questions':[],'evidence_ids':r['evidence_ids'] if r else [],'cutoff':cutoffs[tf],
                            'stage':'PREMATURE','formation_supported':False})
                        x['routes']=list(dict.fromkeys(x['routes']+[route]));x['families']=list(dict.fromkeys(x['families']+list(families)))
                        x['questions'].append(question)
                    for tf,rows in rows_by_tf.items():
                        btc=rows.get('BTCUSDT',{}).get('values',{}).get('progress16')
                        for n,r in rows.items():
                            if not ordinary and any(x.get('provider')=='binance' and x.get('complete') for x in r['fields'].values()):
                                nominate(n,tf,'C_LOCAL_SCALAR_SAMPLE',('F1','F2','F3','F8'),
                                    'Inspect independent selected price evidence at this timeframe.')
                            v=r['values'];quiet=v.get('quiet_percentile') is not None and D(str(v['quiet_percentile']))<=D('.25')
                            if quiet:nominate(n,tf,'C_QUIET',('F2','F3','F6'),'Does historical quiet attach to a pre-known decision reference?')
                            if ordinary:
                                close, upper, lower, width = (v.get(f) for f in
                                    ('close', 'prior_high16', 'prior_low16', 'width16'))
                                if all(x is not None for x in (close, upper, lower, width)) and close > 0:
                                    near = min(abs(close-upper), abs(close-lower))/close
                                    if near <= width/4:
                                        nominate(n,tf,'C_DEVELOPING_BOUNDARY',('F1','F2','F4','F5','F6'),
                                            'Is the approach forming at a defended level or rotating inside balance?')
                                if (v.get('progress16') is not None and btc is not None
                                        and (v['progress16']-1)*(btc-1)<0):
                                    nominate(n,tf,'C_CONTRARY',('F1','F8'),
                                        'Does independent relative behavior survive structure and synchronized comparison?')
                            if ordinary and v.get('displacement') is None and v.get('tr_fraction') is not None:
                                # Unseeded single-bar movement provides a question only.
                                if width and v['tr_fraction'] >= width:
                                    nominate(n,tf,'C_PRICE_SHOCK_GEOMETRY',('F9','F7'),
                                        'Did a displacement relative to recent range stabilize or extend?')
                            if v.get('pressure_upper') or v.get('pressure_lower'):
                                nominate(n,tf,'A_FIXED_WINDOW_PRESSURE_PRECURSOR',('F2','F4','F5','F6'),'Verify separated retreats and the same frozen reference chronology')
                            if v.get('displacement') is not None and D(str(v['displacement']))>=3:
                                nominate(n,tf,'A_POST_SHOCK_PRECURSOR',('F9',),'Has this price shock stabilized or made another extreme? No liquidation assertion.')
                            if btc and v.get('progress16') and abs(D(str(v['progress16']))/D(str(btc))-1)>=D('.015'):
                                nominate(n,tf,'C_RELATIVE_EXCEPTION',('F8','F1'),'Does lag-trained relative evidence survive local structure and peer checks?')
                    for pid,o in registered_results:
                        if o['value'] is None or D(str(o['value']))<=0:continue
                        families=('F1',) if 'CORRECTION' in pid else ('F3','F6') if 'QUIET' in pid else ('F2','F4','F5','F6')
                        nominate(o['instrument']['native_symbol'],o['timeframe'],'A_REGISTERED_PRECURSOR',families,
                            'Reconstruct the original frozen reference and event order; a scalar mask is only an initiating question')
                    for w in prior_watches.values():
                        n=w['native_symbol'];tf=w['timeframe']
                        if n in members and w['identity_hash']==identity[n]:nominate(n,tf,'C_SAVED_WATCH',w['families'],'Reassess original frozen reference without inventing missed events')
                    for n,i in members.items():
                        if i.onboard_at_utc and 0<=(utc(clock())-utc(i.onboard_at_utc)).total_seconds()<=30*86400:
                            for tf in broad_timeframes:
                                nominate(n,tf,'C_NEW_LISTING',('F2','F3','F9'),
                                    'Which shorter-history price structure is sourceable? Missing long baseline stays UNKNOWN.')
                    for cp in report['causal_packs']:
                        for n,positive in cp['positive_observations'].items():
                            families={family for x in positive for bit,(family,side) in BITS.items() if x['qualified_mask']&bit}
                            if families:
                                nominate(n,cp['timeframe'],'A_REMOTE_CAUSAL',sorted(families),
                                    'Verify the remote fixed-age confirmed pivot and ordered events, significance, first obstacle and friction')
                                if (n,cp['timeframe']) in union:union[n,cp['timeframe']]['remote_causal_evidence']=positive
                    # A uniform hash audit is independent of any price/volume
                    # screen and also supplies one native OI investigation lane.
                    from .audit import lottery,allocate
                    ticker_rows={o['native_symbol']:o for p in pulse if p['kind']=='ticker' for o in p['observations']}
                    if recovery and not ordinary:
                        # Independent lightweight precursor questions for source
                        # gaps, stratified by turnover rather than a top-volume
                        # eligibility gate. These never establish a structure.
                        missing=[n for n in ticker_rows if n not in {'BTCUSDT','ETHUSDT'} and
                            all(n not in rows for rows in rows_by_tf.values())]
                        ordered=sorted(missing,key=lambda n:D(str(ticker_rows[n]['values']['quoteVolume'])))
                        cheap=[]
                        for j in range(4):
                            stratum=ordered[len(ordered)*j//4:len(ordered)*(j+1)//4]
                            cheap.extend(lottery(stratum,[cutoffs['15m'],'UNOBSERVED_TURNOVER',j])[:2])
                        for n in cheap:
                            nominate(n,'1h','C_UNOBSERVED_STRATIFIED_SOURCE_RECOVERY',('F1','F2','F3','F4','F8'),
                                'Source gap: inspect this stratified current-market observation without assuming a missed opportunity')
                            union[n,'1h']['evidence_ids']=[ticker_rows[n]['id']] if 'id' in ticker_rows[n] else [
                                ticker_rows[n]['source_response_sha256']]
                        report['cheap_missing_source_recovery']={'unobserved_pool':len(missing),'selected':cheap,
                            'selection':'TWO_HASH_SAMPLES_PER_TURNOVER_QUARTILE; NOT_A_METHOD_OR_OPPORTUNITY_CLAIM'}
                    independent,specialist_faults=([],[]) if route_ablation is not None and 'B' not in route_ablation else sources.independent(as_of=evaluation_time(),eligible=members)
                    facts.update(sources.normalized_facts)
                    report['source_faults'].extend(specialist_faults)
                    for candidate in independent:
                        for family in candidate['families']:
                            nominate(candidate['native_symbol'],candidate['timeframe'],'B_SPECIALIST',(family,),candidate['questions'][0])
                        union[candidate['native_symbol'],candidate['timeframe']]['specialist_source']=candidate
                    nominated_symbols={n for n,tf in union}
                    tail=[n for n in members if n not in {*nominated_symbols,'BTCUSDT','ETHUSDT'}]
                    audit_pool=tail or [n for n in members if n not in {'BTCUSDT','ETHUSDT'}]
                    audit_names=lottery(audit_pool,cutoffs['15m'])[:1]
                    report['prospective_audit']={'registered_at':evaluation_time(),'frozen_cutoffs':cutoffs,
                        'eligible_denominator':len(members),'eligible_set_hash':digest(encode(sorted(members)).encode()),
                        'non_nominated_tail_denominator':len(tail),'draw_pool_denominator':len(audit_pool),'sampling':'UNIFORM_HASH_STRATUM_LOTTERY; ONE_SELECTED_PUBLIC_OI_AUDIT',
                        'sample':[{'symbol':n,'selection_probability':1/len(audit_pool),
                            'identity_hash':identity[n],'from_non_nominated_tail':n in tail,'first_price_observation':ticker_rows.get(n),
                            'price_history_reviewed':False} for n in audit_names],
                        'cheap_baseline':{'top_return':sorted(ticker_rows,key=lambda n:D(str(ticker_rows[n]['values']['priceChangePercent'])),reverse=True)[:5],
                            'top_quote_turnover':sorted(ticker_rows,key=lambda n:D(str(ticker_rows[n]['values']['quoteVolume'])),reverse=True)[:5]},
                        'outcome':'PENDING_PROSPECTIVE_OBSERVATION; NO_EARLY_LEAD_TIME_OR_RECALL_CLAIM'}
                    for n in audit_names:
                        nominate(n,'1h','C_STRATIFIED_AUDIT',tuple(f'F{i}' for i in range(1,10)),
                            'Non-nominated-tail audit; no historical actionability reconstruction')
                    if causal_enabled and not ordinary:
                        from .economic_sources import oi_observation
                        for n in ('BTCUSDT',*audit_names):
                            try:
                                oi=oi_observation(api,members[n]);report['specialist_observations'].append(oi)
                                run_clock.observe(oi['received'])
                                if oi['nomination']:nominate(n,'1h','B_NATIVE_OI_CHANGE',('F9','F8'),
                                    'Native aggregate OI changed; discriminate price shock, carry and ordinary positioning without inferring direction')
                            except (ContractError,KeyError,TypeError,ValueError) as e:
                                report['source_faults'].append({'phase':'native_oi','symbol':n,'code':safe_error(e)})
                    report['nominations']=list(union.values())
                    fetch_selected(('BTCUSDT','ETHUSDT'))
                    context=build_context(facts,as_of=evaluation_time(),eligible_symbols=inventory.eligible_symbols,
                        eligible_known=True,benchmark_ids=benchmark_ids,return_ids=return_ids)
                    report['context']=asdict(context)
                    if ai_research is not None:
                        guidance_started=time.monotonic()
                        ai_plans=ai_research.discover(rows_by_tf,union,at=evaluation_time(),cutoffs=cutoffs,
                            mode=mode,facts=facts,references=references,context=report['context'],config=config,
                            eligible_count=len(eligible), price_packs={p['timeframe']: {
                                'source_id': p['source_id'], 'qualification': p['operating_scope'],
                                'formula_version': p['formula_version'], 'formula_sha256': p['formula_sha256'],
                                'fidelity': ('REMOTE_REPORTED_PRICE_PRECURSOR' if p['source_id']=='BASIS'
                                             else 'LOCAL_CALCULATION_FROM_CLOSED_CANDLES')}
                                for p in report['packs']})
                        investigation_started+=time.monotonic()-guidance_started
                        mark_stage('ai_opportunity_discovery')
                    # Separate watch, exception and structural allocations. All
                    # remaining questions retain NOT_REVIEWED_BUDGET explicitly.
                    if research_exchange is not None:
                        alt, allocations = [], []
                        allocation_study = {'policy': 'COORDINATOR_DISPATCH_FROM_AI_QUESTIONS'}
                    elif recovery:
                        from .audit import investigate
                        mean_cost=sum(history_costs)/len(history_costs) if history_costs else 1
                        remaining=max(0,acquisition_remaining()) if runtime_remaining else None
                        call_left=max(0,getattr(api,'max_sample_calls',history_limit)-api.sample_calls)
                        transport_left=max(0,official_limit-len(api.http.receipts)-pending_point_reserve)
                        width=len(broad_timeframes)
                        feasible=max(0,min(call_left,transport_left))//width
                        if remaining is not None:feasible=min(feasible,int(remaining/max(.001,width*mean_cost)))
                        adaptive_capacity=max(0,feasible-spec['max_targeted_alt_symbols'])
                        alt,allocations,allocation_study=investigate(list(union.values()),context,cutoffs,
                            rows_by_tf,ticker_rows,protected=spec['max_targeted_alt_symbols'],
                            capacity=adaptive_capacity)
                        allocation_study.update(configured_operational_ceiling='DERIVED_FROM_REMAINING_IO_AND_FRESHNESS',
                            remaining_physical_history_calls=call_left,remaining_transport_history_allowance=transport_left,
                            reserved_reconciliation_http_calls=pending_point_reserve,
                            measured_history_mean_seconds=mean_cost,remaining_history_seconds=remaining,
                            adaptive_operational_capacity=adaptive_capacity)
                    else:
                        alt,allocations,allocation_study=allocate(list(union.values()),context,cutoffs,
                            limit=spec['max_targeted_alt_symbols'])
                    control_alt=list(alt)
                    deferred_ai_history = set()
                    versioned_view = bool(ai_research and ai_research.model_view)
                    if ai_plans is not None:
                        from .ai_core import investigate_opportunities
                        # Keep the independent allocation and use its existing
                        # history ceiling. Reserve two intervals per protected name.
                        capacity=(max(0,min(call_left,transport_left)-len(broad_timeframes)*spec['max_targeted_alt_symbols'])
                            if recovery else spec['max_targeted_alt_symbols'])
                        if versioned_view:
                            from .ai_core import reserve_opportunity_history
                            ordered,deferred_ai_history=reserve_opportunity_history(ai_research,ai_plans,
                                capacity=capacity, selected=selected, fetch_selected=fetch_selected)
                            ai_guided_keys={(ai_research.discovery_rows[h['row_id']]['native_symbol'],
                                ai_research.discovery_rows[h['row_id']]['timeframe']) for h in ai_plans
                                if h['question']=='VERIFY_METHOD_SEQUENCE'} & selected.keys()
                        else:
                            ordered=investigate_opportunities(ai_research,ai_plans,capacity=capacity,
                                fetch_selected=fetch_selected,selected=selected,members=members,
                                facts=facts,clock=evaluation_time,mode=mode)
                            ai_guided_keys={(i['native_symbol'],i['timeframe'])
                                for i in ai_research.status['investigations'] if i['status']=='VERIFIED_SOURCE_OBSERVATION'}
                        allocations=[*({'native_symbol':n,'lane':('AI_SELECTED_HISTORY' if versioned_view else 'VERIFIED_AI_OPPORTUNITY')} for n in ordered),*allocations]
                        alt=list(dict.fromkeys([*ordered,*alt]))
                    report['allocation_study']=allocation_study
                    report['targeted_allocation']=allocations
                    report['not_reviewed_budget']=[{**n,'reason':'NOT_REVIEWED_BUDGET'} for n in union.values()
                        if n['native_symbol'] not in {*alt,'BTCUSDT','ETHUSDT'}]
                    # Take the first history for each interval before adding
                    # depth to one name. Rotate the first interval by cutoff
                    # when the available allowance cannot cover all three.
                    from .audit import history_schedule
                    for n,tf in history_schedule(control_alt,union,cutoffs,broad_timeframes):
                        fetch_selected((n,),tf)
                    mark_stage('nomination_context_and_selected_history')
                    investigated={n for n,tf in selected if n not in {'BTCUSDT','ETHUSDT'}}
                    report['investigation_funnel']={'planned_alt_symbols':alt,'actual_alt_symbols':sorted(investigated),
                        'actual_non_context_alt_count':len(investigated),
                        'aligned_history_symbol_timeframes':[{'native_symbol':n,'timeframe':tf,
                            'cutoff':s['cutoff'],'bars':len(b),'source_hash':s['source_response_sha256']}
                            for (n,tf),(b,s) in selected.items() if n not in {'BTCUSDT','ETHUSDT'}],
                        'history_wall_seconds':time.monotonic()-investigation_started,
                        'observed_mean_history_seconds':sum(history_costs)/len(history_costs) if history_costs else None,
                        'protected_audit_budget':spec['max_targeted_alt_symbols'],
                        'operational_capacity':allocation_study.get('adaptive_operational_capacity',0),
                        'wall_budget_seconds':None,
                        'official_endtime_fallback':[{'native_symbol':n,'timeframe':tf,
                            'reason':'REMOTE_ROW_UNAVAILABLE_AT_FROZEN_CUTOFF','source_hash':s['source_response_sha256']}
                            for (n,tf),(b,s) in selected.items() if n not in rows_by_tf.get(tf,{})]}
                    report['nominee_dispositions']=[{'native_symbol':n,'timeframe':tf,'routes':x['routes'],
                        'disposition':'INVESTIGATED' if (n,tf) in selected else
                            'DEFERRED_BUDGET' if any(d['native_symbol']==n and d['timeframe']==tf
                                for d in report.get('investigation_deferred',())) else
                            'SOURCE_GAP' if n in alt else 'DEFERRED_BUDGET',
                        'recheck':'NEXT_ON_DEMAND_RUN; RETAIN_NOMINATION_AND_SOURCE_IDS',
                        'evidence_ids':x['evidence_ids']} for (n,tf),x in union.items()]
                    if (causal_enabled or sources.certificates) and not recovery:
                        from .economic_sources import depth_snapshot
                        for n in alt[:recovery.get('targeted_depth_symbols',len(alt))]:
                            try:
                                depth=depth_snapshot(api,members[n]);report['economic_observations'].append(depth)
                                run_clock.observe(depth['received'])
                            except (ContractError,KeyError,TypeError,ValueError) as e:
                                report['source_faults'].append({'phase':'native_depth','symbol':n,'code':safe_error(e)})
                    # Only decision-relevant current economics are refreshed;
                    # top-of-book never becomes depth or an actual fee tier.
                    econ_ids={}
                    economics = ([p for p in pulse if p['kind'] in ('book','premium')] if ordinary
                                 else api.pulse(inventory,partial=True,kinds=('book','premium')))
                    report['current_economics_health']=[{**{k:v for k,v in p.items() if k!='observations'},
                        'accepted':len(p['observations'])} for p in economics]
                    report['current_economics']={n:[] for n in ('BTCUSDT','ETHUSDT',*alt)}
                    for p in economics:
                        for o in p['observations']:
                            n=o['native_symbol']
                            if n not in report['current_economics']:continue
                            report['current_economics'][n].append(o)
                            if p['kind']!='book':continue
                            for measurement,value,unit in [('RESEARCH_PRICE',(o['values']['bid']+o['values']['ask'])/2,'USDT_PER_BASE'),
                                ('SPREAD_BPS',o['values']['spread_bps'],'BPS')]:
                                f=Fact(fact_id(n,measurement,o['source_response_sha256']),members[n],measurement,value,unit,'CURRENT',
                                    o['source_time_utc'],o['source_time_utc'],o['received_at_utc'],o['received_at_utc'],
                                    'OFFICIAL_BINANCE_TOP_OF_BOOK',o['source_response_sha256'],'EXACT_REPORTED',True,'QUALIFIED',mode,30,
                                    cluster='EXECUTION_FRICTION')
                                facts[f.id]=f;econ_ids.setdefault(n,[]).append(f.id)
                    as_of=evaluation_time()
                    planner=QueryPlanner(budgets={'broad':0,
                        'targeted':0 if ordinary else max(4,official_limit-len(api.http.receipts)),
                        'exception':max(1,len(selected)), 'watch':max(1,len(prior_watches))})
                    for (n,tf),(bars,source) in selected.items():
                        # Cite actual selected bars. They were first available
                        # to this researcher at retrieval, never backdated.
                        for b in bars:
                            facts[b.id]=Fact(b.id,members[n],'SELECTED_CLOSED_BAR',{'close':b.close},'USDT_PER_BASE',tf,
                                b.end,b.end,b.available_at or b.received_at,b.received_at,'OFFICIAL_BINANCE_SELECTED',b.source_hash,
                                'EXACT_REPORTED',True,'QUALIFIED',mode,300*WIDTHS[tf])
                    for (n,tf),(bars,source) in selected.items():
                        if tf not in broad_timeframes:continue
                        if (route_ablation is not None and n not in {'BTCUSDT','ETHUSDT'}
                                and (n,tf) not in union and (n,tf) not in ai_guided_keys):continue
                        benchmark_name='ETHUSDT' if n=='BTCUSDT' else 'BTCUSDT'
                        bench=selected.get((benchmark_name,tf))
                        family=selected_family_facts(bars,members[n].tick_size,as_of=as_of,
                            benchmark=bench[0] if benchmark_name=='BTCUSDT' and bench and len(bench[0])==len(bars) else None)
                        report['selected_research'].append({'native_symbol':n,'timeframe':tf,'source':source,
                            'family_facts':family,
                            'scope':'TARGETED_CURRENT_HISTORICAL_RECONSTRUCTION; NOT_PROSPECTIVE_DISCOVERY'})
                        if recovery and len(bars)>=34:
                            from .numerics import relative_quote_volume,anchored_value
                            from statistics import median
                            values={'close':bars[-1].close,'progress16':bars[-1].close/bars[-17].close,
                                'prior_high16':max(b.high for b in bars[-17:-1]),
                                'prior_low16':min(b.low for b in bars[-17:-1]),
                                'quote_rvol32':relative_quote_volume(bars)}
                            remote=rows_by_tf.get(tf,{}).get(n,{}).get('values',{})
                            checks=[]
                            for label,independent in values.items():
                                actual=remote.get(label)
                                if actual is not None and independent is not None:
                                    tolerance=max(D('1e-9'),abs(independent)*D('1e-8'))
                                    checks.append({'measurement':label,'remote':actual,'independent':independent,
                                        'tolerance':tolerance,'passed':abs(D(str(actual))-independent)<=tolerance})
                            session_ms=bars[-1].open_ms//86400000*86400000
                            session=[b for b in bars if b.open_ms>=session_ms]
                            from datetime import datetime,timezone
                            vwap=anchored_value(session,anchor_ms=session_ms,
                                anchor_known_at=datetime.fromtimestamp(session_ms/1000,
                                    timezone.utc).isoformat()) if session and session[0].open_ms==session_ms else None
                            report['selected_research'][-1]['live_measurements']={
                                'quote_rvol32':values['quote_rvol32'],
                                'quote_rvol_status':'COMPUTED' if values['quote_rvol32'] is not None else 'NOT_AVAILABLE_ZERO_OR_INSUFFICIENT_BASELINE',
                                'quote_rvol_source':'OFFICIAL_CLOSED_QUOTE_VOLUME; LAST_33_BARS',
                                'quote_rvol_independent_ratio':bars[-1].quote_volume/median(b.quote_volume for b in bars[-33:-1])
                                    if median(b.quote_volume for b in bars[-33:-1])>0 else None,
                                'session_whole_bar_q_over_v':vwap,
                                'session_q_over_v_independent':sum((b.quote_volume for b in session),D(0))/sum(
                                    (b.base_volume for b in session),D(0)) if session and sum((b.base_volume for b in session),D(0))>0 else None,
                                'independent_remote_checks':checks,'source_hash':source['source_response_sha256'],
                                'qualification':'SELECTED_TIMESTAMPED_ARITHMETIC; NOT_COMPLETE_METHOD_QUALIFICATION'}
                        terminal_ids={r[0] for r in ledger.db.execute('SELECT reference_id FROM lifecycle WHERE at<=?',(as_of,))}
                        all_swings=swing_references(bars,members[n].tick_size,as_of=as_of)
                        # Reopen the original watch even when a rolling selected
                        # pivot list would no longer propose it from scratch.
                        for w in prior_watches.values():
                            if w['native_symbol']!=n or w['timeframe']!=tf or w['id'] in terminal_ids:continue
                            raw={k:v for k,v in w['reference'].items() if k not in {'id','calculation_dependency_count'}}
                            for field in ('lo','hi','atr','tick'):raw[field]=D(str(raw[field]))
                            raw['source_ids']=tuple(raw['source_ids']);old_ref=ledger.freeze_reference(Reference(**raw))
                            if utc(old_ref.valid_until)<utc(as_of):continue
                            if not all(i in facts for i in old_ref.source_ids):
                                report.setdefault('watch_refresh_faults',[]).append({'watch_id':w['id'],
                                    'status':'SOURCE_COVERAGE_LOST','reason':'ORIGINAL_REFERENCE_SOURCE_OUTSIDE_SELECTED_WINDOW'})
                            elif old_ref.dependency_ids and old_ref.id not in {r.id for r in all_swings}:
                                all_swings.append(old_ref)
                        from .engine_capabilities import analyze_selected,qualified_route_a
                        from .family_engine import VERSION as family_version
                        # Resolve frozen scale before any reducer uses the reference.
                        all_swings=[ledger.freeze_reference(r) for r in all_swings]
                        analytical_refs=[r for r in all_swings if r.id not in terminal_ids and utc(r.valid_until)>=utc(as_of)]
                        try:
                            source_inputs=dict(sources.inputs_for(n,tf,cutoffs[tf],as_of))
                            if tf=='1h':
                                source_inputs['breadth']=next(asdict(claim) for claim in context.claims
                                    if claim.name=='BREADTH_1H_16')
                            report['selected_research'][-1]['analytical_engine']=analyze_selected(
                                bars,members[n].tick_size,cutoff=cutoffs[tf],as_of=as_of,
                                benchmark=bench[0] if bench and len(bench[0])==len(bars) else None,
                                references=analytical_refs,inputs=source_inputs,
                                current_episodes=bool(recovery))
                        except ContractError as error:
                            code=safe_error(error)
                            history_status[n,tf].update(status='EVALUATION_FAILED',reason=code)
                            report['selected_research'].pop()
                            report['source_faults'].append({'phase':'selected_structure','symbol':n,'timeframe':tf,'code':code})
                            continue
                        report['selected_research'][-1]['gap_lifecycle_method']='M08'
                        completed=sorted({h['family'] for h in report['selected_research'][-1]['analytical_engine']['families']
                            if h['status'] in {'COMPUTED','NO_EVENT_IN_COMPLETE_WINDOW'}})
                        history_status[n,tf].update(evaluation_completed=bool(completed),
                            status='EVALUATED' if completed else 'EVALUATION_INCOMPLETE',
                            evaluated_families=completed)
                        report['selected_research'][-1]['analytical_source_gaps']=[{
                            'family':h['family'],'status':h['status'],'reason':h.get('details',{}),
                            'source_hash':source['source_response_sha256'],'cutoff':cutoffs[tf],
                            'opportunity_absence_established':False}
                            for h in report['selected_research'][-1]['analytical_engine']['families']
                            if h['status'] not in {'COMPUTED','NO_EVENT_IN_COMPLETE_WINDOW'}]
                        # The registered adapter is exercised in ordinary scans,
                        # while current new full-family source gates stay closed.
                        report['selected_research'][-1]['analytical_route_a']=qualified_route_a(
                            report['selected_research'][-1]['analytical_engine'],None,
                            native_symbol=n,timeframe=tf,cutoff=cutoffs[tf])
                        # Wider selected reference metadata supplies the actual
                        # first opposing obstacle; no universe history download.
                        obstacle_refs=[r for r in all_swings if r.id not in terminal_ids]
                        remote_rows=next((cp['positive_observations'].get(n,[]) for cp in report['causal_packs'] if cp['timeframe']==tf),[])
                        native_masks=oracle_masks(bars[-299:]) if remote_rows else {}
                        exported_masks={label:next((D(x['mask']) for x in remote_rows if x['column']==label),D(0))
                            for label in ('boundary_8','boundary_12','boundary_16')}
                        compared=next((cp for cp in report['causal_packs'] if cp['timeframe']==tf and n in cp['evaluated_symbols']),None)
                        if compared is not None and not remote_rows:
                            native_masks=oracle_masks(bars[-299:])
                        masks_match=native_masks==exported_masks
                        if compared is not None:
                            compared.setdefault('selected_independent_verifications',[]).append({'symbol':n,
                                'source_response_hash':source['source_response_sha256'],'cutoff':cutoffs[tf],
                                'native_masks':native_masks,'remote_masks':exported_masks,'passed':masks_match})
                            if not masks_match:
                                compared['qualification']='REVOKED_SELECTED_ORACLE_MISMATCH'
                                compared['qualified_method_predicates_evaluated']=0
                        remote_ages={x['pivot_age'] for x in remote_rows if x['qualified_mask']}
                        remote_refs=[r for r in all_swings if any(utc(r.created_at).timestamp()*1000==bars[-1-age].open_ms for age in remote_ages)]
                        proposed=[r for r in equal_level_references(bars,members[n].tick_size,as_of=as_of)
                            if utc(r.valid_until)>=utc(as_of)]
                        # The older retrospective boundary stream retains its scoped mask
                        # verification and supplies historical context where a current
                        # family reducer had no time-local event.
                        interpreted_ids={h['reference_id'] for h in
                            report['selected_research'][-1]['analytical_engine']['families'] if h['timeline']}
                        proposed.extend(r for r in remote_refs if r.id not in interpreted_ids)
                        refs=list({r.id:ledger.freeze_reference(r) for r in proposed if r.id not in terminal_ids}.values())
                        references.extend(r for r in [*obstacle_refs,*refs] if r.id not in {v.id for v in references})
                        for r in obstacle_refs:
                            if r.id not in {v.id for v in refs}:bundles.append((r,[],[]))
                        new_cards,new_refs,new_bundles=formation_cards(
                            report['selected_research'][-1]['analytical_engine'],members[n],facts,
                            cutoff=cutoffs[tf],as_of=as_of,mode=mode,
                            qualified_families=sources.qualified(n,tf,cutoffs[tf],as_of=as_of,formula_version=family_version),
                            origins=tuple(union.get((n,tf),{}).get('routes',())) or ('C_SELECTED_FORMATION',),
                            initiator_methods=tuple([union[n,tf]['specialist_source']['specialist_method']]) if
                                (n,tf) in union and 'specialist_source' in union[n,tf] else (),
                            freeze=ledger.freeze_reference)
                        references.extend(r for r in new_refs if r.id not in {v.id for v in references})
                        bundles.extend(new_bundles)
                        for c in new_cards:
                            c=replace(c,evidence_ids=(*c.evidence_ids,*econ_ids.get(n,())))
                            from .admission_facts import attach
                            depth=next((d for d in report['economic_observations'] if d['native_symbol']==n),None)
                            added,assessment=attach(c,facts,obstacle_refs,bars,members[n],source,depth,
                                completion['economics'],as_of=as_of)
                            cards.append(replace(c,evidence_ids=added))
                        for ref in refs:
                            result=boundary_events(ref,bars,as_of=as_of)
                            bundles.append((ref,result['events'],result['hypotheses']))
                            if not result['hypotheses'] or not result['events']:
                                continue
                            primary=max((h for h in result['hypotheses'] if h['family'] in {'F2','F4','F5'}),
                                key=lambda h:(h['current_formation_verdict']=='SUPPORTED',len(h['supporting_ids']),h['family']))['family']
                            fid=fact_id(ref.id,cutoffs[tf],'CAUSAL')
                            remote_families={family for row in remote_rows for bit,(family,side) in BITS.items()
                                if row['qualified_mask']&bit and side==ref.direction
                                and utc(ref.created_at).timestamp()*1000==bars[-1-row['pivot_age']].open_ms}
                            causal_qualified=primary in remote_families and masks_match
                            facts[fid]=Fact(fid,members[n],'CAUSAL_SEQUENCE',True,'BOOLEAN',tf,cutoffs[tf],
                                source['receipt']['received_at_utc'],source['receipt']['received_at_utc'],source['receipt']['received_at_utc'],
                                'TARGETED_CAUSAL_RECONSTRUCTION',source['source_response_sha256'],
                                'SYNCHRONIZED_REMOTE_RECONSTRUCTION',True,'QUALIFIED' if causal_qualified else 'TRIAL',mode,2*WIDTHS[tf])
                            card=boundary_card(ref,result,cutoff=cutoffs[tf],evidence_ids=(fid,*econ_ids.get(n,())),primary_family=primary,
                                mode=mode,origins=('A_REMOTE_CAUSAL' if causal_qualified else 'C_TARGETED_SOURCE_BACKED_CAUSAL_WATCH',),
                                qualification='QUALIFIED' if causal_qualified else 'TRIAL')
                            if ref.origin.startswith('EQH_EQL:'):card=replace(card,method_ids=('M04','M05'))
                            if completion.get('enabled'):
                                from .admission_facts import attach
                                depth=next((d for d in report['economic_observations'] if d['native_symbol']==n),None)
                                added,assessment=attach(card,facts,obstacle_refs,bars,members[n],source,depth,
                                    completion['economics'],as_of=as_of)
                                card=replace(card,evidence_ids=added)
                                report.setdefault('admission_assessments',[]).append({'card_id':card.id,**assessment})
                            cards.append(card)
                    # The same bounded planner runs for every interpreted card.
                    # A query must document alternative dispositions before I/O.
                    from .context import investigation_order
                    cards=investigation_order(cards,context,prioritized=context_prioritized)
                    report['context_questions']={'actual_order':'CONTEXT_PRIORITY' if context_prioritized else 'NEUTRAL',
                        'agenda':context.agenda,'raw_nomination_set_unchanged':True,
                        'verification_allowance':dict(planner.budgets),'eligibility_or_direction_veto':False}
                    for index,c in enumerate(cards):
                        # A quoted crossing witnessed in an earlier voluntary
                        # run remains consumed even if price later returns before
                        # another completed candle. Never skip that obstacle.
                        carried=[]
                        for observation in report['consumed_obstacles']:
                            if (observation['candidate_reference_id']==c.reference.id
                                    and observation['event_window_start']==c.window_start
                                    and observation['identity_hash']==identity[c.native_symbol]):
                                from .contracts import Instrument
                                raw=observation['fact'];witness=Fact(**{**raw,'instrument':Instrument(**raw['instrument'])})
                                facts[witness.id]=witness;carried.append(witness.id)
                        if carried:c=replace(c,evidence_ids=tuple(dict.fromkeys((*c.evidence_ids,*carried))))
                        if research_exchange is not None:
                            cards[index] = c
                            continue
                        refs_for=[r for r in references if r.native_symbol==c.native_symbol]
                        before=review_card(c,facts,refs_for,as_of=as_of)
                        own_ids=set(c.evidence_ids)|set(c.reference.source_ids)|{i for e in c.events for i in e['source_ids']}
                        answers,decisions=planner.investigate(c,decision_questions(before),sources.questions(c,as_of,before),
                            {i:facts[i] for i in own_ids},as_of=as_of,adapters=sources.adapters,max_steps=min(16,len(decision_questions(before))))
                        facts.update(answers)
                        added=tuple(i for i in answers if i not in own_ids and answers[i].instrument.native_symbol==c.native_symbol)
                        cards[index]=replace(c,evidence_ids=tuple(dict.fromkeys((*c.evidence_ids,*added))))
                        after=review_card(cards[index],facts,refs_for,as_of=as_of) if added else before
                        for decision in decisions:
                            q=decision.get('question')
                            report['planner'].append({'card_id':c.id,'status':decision['status'],
                                'next_fact':q.fact if q else None,'possible_decision_changes':q.changes if q else (),
                                'query_id':decision['query'].key if decision.get('query') else None,
                                'shared_source_gap_key':decision.get('source_gap_key'),
                                'stage_before':before['stage'],'stage_after':after['stage'],
                                'rival_or_admission_changed':decision['status'] in {'QUERY','CACHED'} and (
                                    before['stage']!=after['stage'] or before['economics']!=after['economics']
                                    or before['room']!=after['room'] or before['missing_necessary_inputs']!=after['missing_necessary_inputs'])})
                    report['question_audit']=planner.audit
                    report['planner_raw_hypothesis_links']=len(report['planner'])
                    consolidated={};meaningful=[]
                    for p in report['planner']:
                        key=p.get('shared_source_gap_key') or ('NO_MORE_DECISIVE_QUESTIONS' if
                            p['status']=='STOP_NO_DECISION_CHANGING_QUERY' else None)
                        if key and not p['rival_or_admission_changed']:
                            if key not in consolidated:
                                consolidated[key]={**p,'affected_card_ids':[],'shared_gap_reuses':0}
                                meaningful.append(consolidated[key])
                            consolidated[key]['affected_card_ids'].append(p['card_id'])
                            consolidated[key]['shared_gap_reuses']+=1
                        else:meaningful.append(p)
                    report['planner']=meaningful
                    if recovery and research_exchange is None:
                        from .admission_facts import refresh_selected
                        preferred_symbols = {ai_research.discovery_rows[h['row_id']]['native_symbol']
                            for h in (ai_plans or ())} if ai_research else set()
                        cards,depths,point_faults,as_of=refresh_selected(cards,facts,references,api,inventory,
                            completion['economics'],clock=evaluation_time,max_depth=recovery['targeted_depth_symbols'],
                            preferred_symbols=preferred_symbols,existing_depths=report['economic_observations'])
                        existing_hashes={(d['native_symbol'],d['source_hash']) for d in report['economic_observations']}
                        report['economic_observations'].extend(d for d in depths if (d['native_symbol'],d['source_hash']) not in existing_hashes)
                        report['source_faults'].extend(point_faults)
                        from .method_engine import specialist_method
                        for sample in report['selected_research']:
                            depth=next((d for d in depths if d['native_symbol']==sample['native_symbol']),None)
                            if depth:
                                observed=specialist_method('M25',snapshot=depth)
                                observed.update(source_hash=depth['source_hash'],source_time=depth['time'],
                                    scope='CURRENT_DISPLAYED_DEPTH_ONLY; NO_PERSISTENT_WALL_OR_EXECUTED_ABSORPTION')
                                sample['analytical_engine']['methods']=[observed if m['method_id']=='M25' else m
                                    for m in sample['analytical_engine']['methods']]
                    reviews=[review_card(c,facts,[r for r in references if r.native_symbol==c.native_symbol],as_of=as_of) for c in cards]
                    mark_stage('structure_methods_questions_and_point_refresh')
                    if ai_plans is not None:
                        if versioned_view:
                            from .ai_core import specialist_points
                            reconstructions={(row['native_symbol'],row['timeframe']): {
                                item['method_id']:item for item in row['analytical_engine']['methods']}
                                for row in report['selected_research']}
                            investigate_opportunities(ai_research,ai_plans,capacity=0,
                                fetch_selected=fetch_selected,selected=selected,members=members,
                                facts=facts,clock=evaluation_time,mode=mode,reconstructions=reconstructions,
                                points=specialist_points(report,members,as_of=as_of,mode=mode),
                                specialist=getattr(sources, 'method_observations', {}),
                                client=(client if live_scope else None),as_of=as_of,
                                deferred=deferred_ai_history)
                        from .candidate_review import conditional_research
                        conditional,_=conditional_research(reviews,cards,facts,references,as_of=as_of)
                        shortlist_reviews=list(reviews)
                        shortlist_cards=list(cards)
                        shortlist_conditional=list(conditional)
                        ai_decisions=ai_research.shortlist(cards,reviews,facts,at=as_of,mode=mode,
                            context=report['context'],config=config,conditional=conditional,
                            shadow_selected=report['selected_research'] if versioned_view or mode!='LIVE' else ())
                        mark_stage('ai_structural_interpretation')
                        if mode=='LIVE' and cards and recovery:
                            cards,depths,point_faults,as_of=refresh_selected(cards,facts,references,api,inventory,
                                completion['economics'],clock=evaluation_time,max_depth=recovery['targeted_depth_symbols'],
                                preferred_symbols=preferred_symbols,existing_depths=report['economic_observations'])
                            existing_hashes={(d['native_symbol'],d['source_hash']) for d in report['economic_observations']}
                            report['economic_observations'].extend(d for d in depths if (d['native_symbol'],d['source_hash']) not in existing_hashes)
                            report['source_faults'].extend(point_faults)
                            report['point_reconciliation']={'as_of':as_of,'depth_snapshots':len(depths),
                                'source_faults':point_faults,'closed_structure_recomputed':False}
                            reviews=[review_card(c,facts,[r for r in references if r.native_symbol==c.native_symbol],
                                as_of=as_of) for c in cards]
                    revoked_tfs={p['timeframe'] for p in report['causal_packs'] if p['qualification']=='REVOKED_SELECTED_ORACLE_MISMATCH'}
                    for r in reviews:
                        if r['reference']['timeframe'] in revoked_tfs and r['stage'] in {'READY_FOR_DEEP','FAST_WITH_ROOM','CONDITIONAL_FOR_DEEP'}:
                            r['stage']='UNKNOWN';r['reason_code']='REMOTE_CAUSAL_ORACLE_MISMATCH'
                            r['missing_necessary_inputs'].append('REQUALIFIED_REMOTE_CAUSAL_SOURCE')
                    if report.get('clock_anomalies'):
                        for r in reviews:
                            if r['stage'] in {'READY_FOR_DEEP','FAST_WITH_ROOM','CONDITIONAL_FOR_DEEP'}:
                                r['stage']='UNKNOWN';r['reason_code']='CLOCK_COHERENCE_UNQUALIFIED'
                                r['missing_necessary_inputs'].append('CLOCK_COHERENCE')
                    if research_exchange is None:
                        reviewed=shortlist(reviews,coverage=report['coverage'])
                    else:
                        # Preserve watch/lifecycle projections used by the ledger.
                        reviewed={'shortlist': [], 'near_misses': [], 'pairwise_comparison': [],
                                  'family_fronts': {}, 'exposure_groups': {},
                                  'empty_shortlist_reason': None,
                                  'watches': [r for r in reviews if r['stage'] not in {'LATE','INVALIDATED'}],
                                  'invalidations': [r for r in reviews if r['stage']=='INVALIDATED'],
                                  'late': [r for r in reviews if r['stage']=='LATE']}
                    for field in ('shortlist','near_misses','invalidations'):report[field]=reviewed[field]
                    report['late']=reviewed['late']
                    report['empty_shortlist_reason']=reviewed['empty_shortlist_reason']
                    watch_rows={}
                    for r in reviewed['watches']:
                        ref=r['reference'];wid=ref['id'];prior=prior_watches.get(wid)
                        if wid in watch_rows:
                            w=watch_rows[wid]
                            w['families']=tuple(sorted(set(w['families'])|set(r['family_ids'])))
                            w['interpretations'].append({'card_id':r['card_id'],'family':r['primary_family'],
                                'stage':r['stage'],'reason':r['reason_code'],'next_question':r['next_deep_analyst_question']})
                            continue
                        watch_rows[wid]={'id':wid,'native_symbol':r['instrument'],'timeframe':ref['timeframe'],
                            'families':r['family_ids'],'identity_hash':identity[r['instrument']],
                            'first_seen':prior['first_seen'] if prior else as_of,'last_checked':as_of,
                            'last_verified_cutoff':cutoffs[ref['timeframe']],
                            'reference':ref,'stage':r['stage'],'review':r,'next_review':r['trigger_to_investigate'],
                            'interpretations':[{'card_id':r['card_id'],'family':r['primary_family'],
                                'stage':r['stage'],'reason':r['reason_code'],'next_question':r['next_deep_analyst_question']}],
                            'gap_status':'GAP_UNOBSERVED' if any(g['status']=='GAP_UNOBSERVED' and r['instrument'] in g['symbols']
                                for g in report['time_gaps']) else None}
                    report['watches'].extend(watch_rows.values())
                    known={w['id'] for w in report['watches']}|{r['reference']['id'] for r in report['invalidations']}
                    for w in prior_watches.values():
                        if w['id'] in known:continue
                        reason=('DELISTED_OR_CHANGED_CONTRACT_IDENTITY' if w['native_symbol'] not in identity or
                            identity[w['native_symbol']]!=w['identity_hash'] else 'REFERENCE_EXPIRED' if
                            utc(w['reference']['valid_until'])<utc(as_of) else None)
                        if reason:
                            report['invalidations'].append({'watch_id':w['id'],'reason':reason,'last_viable_reference':w['reference']})
                            raw={k:v for k,v in w['reference'].items() if k not in {'id','calculation_dependency_count'}}
                            for k in ('lo','hi','atr','tick'):raw[k]=D(str(raw[k]))
                            raw['source_ids']=tuple(raw['source_ids'])
                            ref=Reference(**raw)
                            if ref.id not in {t[0].id for t in terminals}:
                                terminals.append((ref,'EXPIRED' if reason=='REFERENCE_EXPIRED' else 'INVALIDATED',as_of))
                        else:report['watches'].append({**w,'stage':'UNKNOWN','last_checked':as_of,
                            'gap_status':'GAP_UNOBSERVED','next_review':'Original reference not covered by this bounded selected history; reassess current validity'})
                    report['context_order_study']=matched_budget_study(cards,context,min(len(cards),4))
                    report['cache_reusable']=all(
                        (p['evaluated']>0 or p['complete_analytical_pack_symbols'] or
                         p.get('operating_scope')=='LOCAL_COMPLEMENT_SAMPLE; REMOTE_UNQUALIFIED')
                        and not p['truncated_attempts'] for p in report['packs'])
                    report['coverage']['targeted_symbol_timeframes']=len(selected)
                    report['coverage']['targeted_causal_references']=len(cards)
                    report['coverage']['price_precursors_by_timeframe']={p['timeframe']:{
                        **{k:p[k] for k in ('requested','evaluated','returned','missing','failed','unsupported')},
                        'eligible':len(eligible),'columns':len(p['column_ids']),
                            'quiet_percentile_at_most_025':sum(r['values'].get('quiet_percentile') is not None and
                                D(str(r['values']['quiet_percentile']))<=D('.25') for r in p['measurements'].values())}
                        for p in report['packs']}
                    report['coverage']['methods_by_timeframe']={tf:{m['id']:{'eligible':len(members),'remote_evaluated':0,
                        'remote_requested':0,'remote_returned':0,'remote_missing':0,'remote_failed':0,
                        'targeted_only':len({c.native_symbol for c in cards if c.timeframe==tf and m['id'] in c.method_ids}),
                        'unsupported_or_unqualified':len(members),'remote_evaluable':None,
                        'qualified_remote_evaluated':0,'full_method_unqualified':len(members),
                        'remote_unsupported':len(members),'excluded_contracts':len(inventory.excluded),
                        'reason':m['remote_qualification']} for m in report['method_coverage']['methods']} for tf in ('1h','15m','4h')}
                    for cp in report['causal_packs']:
                        for mid in ('M03','M05'):
                            cov=report['coverage']['methods_by_timeframe'][cp['timeframe']][mid]
                            cov.update(remote_requested=cp['requested'],remote_evaluated=cp['evaluated'],
                                remote_returned=cp['returned'],remote_failed=cp['failed'],remote_missing=cp['missing'],
                                remote_evaluable=cp['evaluated'],qualified_remote_evaluated=cp['qualified_method_predicates_evaluated'],
                                remote_unsupported=cp['unsupported'],remote_deferred=cp['deferred'],
                                remote_not_evaluated=cp['not_evaluated'],qualification=cp['qualification'],
                                unsupported_or_unqualified=len(members),complete_method_evaluated=0,
                                predicate_scope='SOURCE_QUALIFIED_FIXED_AGE_BOUNDARY_F2_LOWER_F4_F5_NOMINATION_SUBCLASS',
                                reason='FULL_METHOD_NOT_CLAIMED; F2_UPPER_POSITIVE_UNQUALIFIED; TARGETED_TICK_AND_INITIATIVE_CHECKS_REQUIRED')
                    report['coverage']['production_remote_method_evaluated']=sum(p['qualified_method_predicates_evaluated'] for p in report['causal_packs'])
                    report['coverage']['families_by_timeframe']={tf:{f'F{i}':{
                        'eligible':len(members),'remote_predicate_requested':next((p['requested'] for p in report['causal_packs'] if p['timeframe']==tf),0) if i in (2,4,5) else 0,
                        'remote_predicate_evaluated':next((p['evaluated'] for p in report['causal_packs'] if p['timeframe']==tf),0) if i in (2,4,5) else 0,
                        'remote_predicate_qualified':next((p['qualified_method_predicates_evaluated']
                            for p in report['causal_packs'] if p['timeframe']==tf),0) if i in (2,4,5) else 0,
                        'complete_family_evaluated':0,'status':'NARROW_CAUSAL_NOMINATION' if i in (2,4,5) and any(
                            p['timeframe']==tf and p['qualified_method_predicates_evaluated'] for p in report['causal_packs'])
                            else 'TARGETED_OR_UNQUALIFIED'}
                        for i in range(1,10)} for tf in ('1h','15m','4h')}
                    # Selected algorithm execution and qualified formation are
                    # distinct from broad coverage, including valid no-events.
                    from .engine_capabilities import manifest as analytical_manifest
                    capabilities=analytical_manifest(config)
                    report['research_coverage']={'version':'research-coverage-6b.1',
                        'scope':'SELECTED_HISTORY_ALGORITHM_EXECUTION; REMOTE_LEDGER_HAS_SEPARATE_SCOPE','by_timeframe':{}}
                    for tf in ('1h','15m','4h'):
                        engines=[s for s in report['selected_research'] if s['timeframe']==tf]
                        rows={}
                        for kind,ids in [('families',[f'F{i}' for i in range(1,10)]),
                                         ('methods',[f'M{i:02d}' for i in range(1,32)])]:
                            rows[kind]={}
                            for mid in ids:
                                results=[(s['native_symbol'],r) for s in engines for r in s['analytical_engine'][kind]
                                    if r.get('family',r.get('method_id'))==mid]
                                evaluated={n for n,r in results if r['status'] in {'COMPUTED','NO_EVENT_IN_COMPLETE_WINDOW'}}
                                positive={n for n,r in results if bool(r.get('timeline')) or r.get('value') not in (None,[],{})}
                                supported={n for n in evaluated if mid in sources.qualified(n,tf,cutoffs[tf],
                                    field=kind,as_of=as_of)}
                                state=next(r['status'] for r in capabilities[kind] if r['id']==mid)
                                rows[kind][mid]={'eligible':ir['eligible_contracts'],
                                    'scope_inventory':len(members),'requested':len({n for n,r in results}),
                                    'evaluated':len(evaluated),'returned':len(evaluated),'positive_or_nonempty_result':len(positive),
                                    'source_qualified_selected':len(supported),'source_unqualified_selected':len(evaluated-supported),
                                    'unsupported':len(members) if state in {'SOURCE_CAPABILITY_REQUIRED','DEFINITION_PENDING'} and not supported else 0,
                                    'not_evaluated_budget':len({x['native_symbol'] for x in report['not_reviewed_budget'] if x['timeframe']==tf}),
                                    'failed_or_history_unknown':[{'symbol':n,'status':r['status']} for n,r in results
                                        if r['status'] not in {'COMPUTED','NO_EVENT_IN_COMPLETE_WINDOW'}],
                                    'code_state':state,'live_eligible_universe_coverage':False,
                                    'empirical_discovery_usefulness':'UNMEASURED'}
                        report['research_coverage']['by_timeframe'][tf]=rows
                    report['route_coverage']={route:{'eligible':ir['eligible_contracts'],
                        'unit':'UNIQUE_SYMBOL_TIMEFRAME',
                        'requested':len({(x['native_symbol'],x['timeframe']) for x in union.values() if any(r.startswith(route+'_') for r in x['routes'])}),
                        'evaluated':len({(n,tf) for (n,tf),entry in history_status.items() if entry['evaluation_completed']
                            and (n,tf) in union and any(r.startswith(route+'_') for r in union[n,tf]['routes'])}),
                        'returned':len({(n,tf) for n,tf in selected if (n,tf) in union
                            and any(r.startswith(route+'_') for r in union[n,tf]['routes'])}),
                        'hypothesis_card_records':len({c.id for c in cards if any(r.startswith(route+'_') for r in c.origins)}),
                        'not_evaluated_budget':len([x for x in report['not_reviewed_budget'] if any(r.startswith(route+'_') for r in x['routes'])]),
                        'unsupported':len(members) if route=='B' and not independent else 0,
                        'failed':len(specialist_faults) if route=='B' else 0} for route in ('A','B','C')}
                    report['research_comparisons']=reviewed['pairwise_comparison']
                    report['family_fronts']=reviewed['family_fronts'];report['exposure_groups']=reviewed['exposure_groups']
                    if research_exchange is not None:
                        from .research_evidence import ResearchEvidence
                        from .research_loop import run_research
                        research_evidence = ResearchEvidence(report, members=members, facts=facts,
                            cards=cards, references=references, histories=selected, api=api, client=client,
                            sources=sources, live_scope=live_scope, clock=evaluation_time,
                            config=config, quarantined=quarantined, supplemental=registered_results,
                            pulse=pulse, inventory=inventory,
                            invalidated=(ref.id for ref, kind, _ in terminals if kind == 'INVALIDATED'),
                            acquired_histories=acquired_histories, structural_time=acquisition_remaining)
                        research_scope = research_evidence.coverage(inventory.at(evaluation_time()))
                        report['coverage']['all_market_structurally_covered'] = research_scope['structure_complete']
                        mark_stage('evidence_available_for_research')
                        report['market_research'] = run_research(run_id=job_id, index=research_evidence.index,
                            members=eligible-quarantined, coverage=research_scope, context=research_evidence.context,
                            clock=evaluation_time, remaining=runtime_remaining, exchange=research_exchange,
                            investigate=research_evidence.investigate, refresh=research_evidence.refresh,
                            rolling_context=rolling_context,publish_overview=research_overview,progress=start_operation,
                            checkpoint=(lambda evidence: checkpoint('research_interaction', evidence))
                            if checkpoint else None)
                        report['market_research']['scope']['source_faults'] = list(report['source_faults'])
                        report['market_research']['resources'] = {
                            'binance_limit_weight_per_minute': getattr(getattr(api.http,'http',None), 'binance_weight_limit', None),
                            'binance_request_weight': sum(r.get('binance_request_weight',0) for r in api.http.receipts),
                            'binance_physical_requests': len(api.http.receipts),
                            'basis_physical_requests': len(client.http.receipts),
                            'basis_http_allowance': basis_policy,
                            'basis_remaining_quota': None,
                            'compatible_history_reuses': research_evidence.history_reuse,
                            'broad_transition_analysis': report.get('broad_transition_resources', {}),
                        }
                        mark_stage('research_reconciled')
                    if offline_graph is not None:
                        offline_graph['selected_analytical_engine'] = [
                            {'native_symbol': s['native_symbol'], 'timeframe': s['timeframe'],
                             'analytical_engine': dict(s['analytical_engine'])}
                            for s in report['selected_research']]
                    # Detectors execute in full; reports retain decisions and
                    # content hashes rather than replicate each method's large
                    # shared reference/event graph dozens of times.
                    for s in report['selected_research']:
                        analytical=s['analytical_engine']
                        analytical['methods']=[{k:v for k,v in m.items() if k!='value'} |
                            {'value_sha256':digest(encode(m['value']).encode())} for m in analytical['methods']]
                        analytical['families']=[{k:v for k,v in h.items() if k not in {'timeline','reference'}} |
                            {'ordered_event_ids':[e['id'] for e in h['timeline']]} for h in analytical['families']]
                    from .structures import reference_summary
                    for field in ('invalidations','near_misses','late'):
                        report[field]=[compact_disposition(r) for r in report.get(field,())]
                    for w in report['watches']:
                        if 'review' in w:w['review']=compact_disposition(w['review'])
                        w['reference']=reference_summary(w['reference'])
            except Exception as e:
                if ordinary:
                    category = 'SOURCE_ACCESS' if isinstance(e, ProviderError) else 'INTERNAL_RESEARCH'
                    diagnostic = failure_diagnostic(e, category, active_phase,
                                                    last_completed_operation=last_completed)
                    report['market_research'] = failed_research(diagnostic, evaluation_time())
                elif not isinstance(e, (ContractError, KeyError, TypeError, ValueError, IndexError)):
                    raise
                else:
                    report['source_faults'].append({'phase':'scan','code':safe_error(e)})
                report['cache_reusable']=False
                report['shortlist']=[]
                report['operating_mode']='CONTEXT_ONLY_DEGRADED' if 'inventory' in report else 'PAUSE_UNQUALIFIED'
                if previous:
                    report['watches']=[{**w,'stage':'UNKNOWN','gap_status':'GAP_UNOBSERVED',
                        'next_review':'Source recovery required; retain last viable frozen reference'} for w in previous['watches']]
            receipts=[*api.http.receipts,*client.http.receipts];durations=sorted(r['elapsed_ms'] for r in receipts)
            report['request_receipts']=receipts;report['completed_at_utc']=evaluation_time()
            if mode != 'LIVE':
                from .replay import offline_price_coverage
                report['offline_price_coverage'] = offline_price_coverage(
                    report, sources.screen_source, timeframes=broad_timeframes)
            if report['shortlist'] and cards:
                # Admission evidence may age while the remaining cards are
                # reviewed. Validate the exported shortlist at completion too.
                by_card={c.id:c for c in cards};fresh_handoffs=[]
                for old in report['shortlist']:
                    checked=review_card(by_card[old['card_id']],facts,
                        [r for r in references if r.native_symbol==old['instrument']],as_of=report['completed_at_utc'])
                    if checked['stage'] in {'READY_FOR_DEEP','FAST_WITH_ROOM','CONDITIONAL_FOR_DEEP'}:fresh_handoffs.append(checked)
                    else:report['near_misses'].append({**checked,'admission_reason':'SOURCE_OR_CUTOFF_AGED_BEFORE_EXPORT'})
                report['shortlist']=fresh_handoffs
            if report.get('prospective_audit'):
                samples=report['prospective_audit']['sample']
                for sample in samples:
                    if cached:
                        review=sample.get('history_review')
                        if review is not None:review['snapshot_reused']=True
                        continue
                    timeframes={tf:history_status.get((sample['symbol'],tf),{
                        'selected':False,'attempted':False,'responded':False,'accepted':False,
                        'evaluation_completed':False,'status':'NOT_EVALUATED','cutoff':cutoffs[tf]})
                        for tf in broad_timeframes}
                    complete=all(entry['evaluation_completed'] for entry in timeframes.values())
                    sample['history_review']={'required_timeframes':list(broad_timeframes),'timeframes':timeframes,
                        'required_history_accepted':all(entry['accepted'] for entry in timeframes.values()),
                        'required_coverage_obtained':all(entry.get('coverage_obtained',False) for entry in timeframes.values()),
                        'structural_evaluation_completed':complete,'snapshot_reused':False,
                        'scope':'SELECTED_PRICE_STRUCTURE; FULL_METHOD_QUALIFICATION_SEPARATE'}
                    sample['price_history_reviewed']=complete
                report['prospective_audit']['history_review_counts']={'drawn':len(samples),
                    'selected':sum(any(t['selected'] for t in s.get('history_review',{}).get('timeframes',{}).values()) for s in samples),
                    'completed':sum(s['price_history_reviewed'] for s in samples),
                    'incomplete_or_unreviewed':sum(not s['price_history_reviewed'] for s in samples)}
            if previous and previous.get('prospective_audit'):
                current={o['native_symbol']:o for p in pulse if p['kind']=='ticker' for o in p['observations']} if 'pulse' in locals() else {}
                follow=[]
                for sample in previous['prospective_audit']['sample']:
                    old=sample.get('first_price_observation');new=current.get(sample['symbol'])
                    if old and new and report.get('inventory',{}).get('identity_hashes',{}).get(sample['symbol'])==sample['identity_hash']:
                        follow.append({'symbol':sample['symbol'],'from':old['received_at_utc'],'to':new['received_at_utc'],
                            'observed_gross_return':D(str(new['values']['lastPrice']))/D(str(old['values']['lastPrice']))-1,
                            'interpretation':'SHORT_ELAPSED_POINT_OBSERVATIONS; NOT_PROFITABILITY_OR_FULL_UNIVERSE_RECALL'})
                report['prospective_follow_up']=follow
            from .handoff import make_export,consult_changed_cards
            if ai_research is not None:
                report['consultant']={'status':ai_research.status['state'],
                    'observed_model_attempts':ai_research.status['provider_attempts']}
            elif research_exchange is not None:
                report['consultant']={'status':report.get('market_research',{}).get('state','FAILED'),
                                      'observed_model_attempts':None}
            elif native_review_dir is None:
                report['consultant']=consult_changed_cards(cards)
            else:
                from .agent_review import exchange as native_exchange
                from functools import partial
                exchange=partial(native_exchange,audit_config=native_audit_config,require_identity=mode=='LIVE')
                native_cards=() if cached and same_source_admission else cards
                report['consultant']=exchange(native_review_dir,native_cards,facts,as_of=report['completed_at_utc'],
                    context=report.get('context'),reviews=reviews,cached=cached,
                    previous=previous.get('consultant') if previous else None,max_cards=native_max_cards)
                report['llm_status']=report['consultant']['status']
            report['time_integrity_status']='CLOCK_UNCERTAINTY; NO_READY' if report.get('clock_anomalies') else 'NORMAL'
            if report.get('clock_anomalies') and report['shortlist']:
                for r in report['shortlist']:
                    report['near_misses'].append({**r,'stage':'UNKNOWN','reason_code':'CLOCK_COHERENCE_UNQUALIFIED'})
                report['shortlist']=[]
            if recovery and research_exchange is None:
                from .candidate_review import conditional_research,active_coin_watches
                current_reviews=[review_card(c,facts,[r for r in references if r.native_symbol==c.native_symbol],
                    as_of=report['completed_at_utc']) for c in cards]
                report['active_coin_watchlist']=active_coin_watches(current_reviews,as_of=report['completed_at_utc'])
                if cached:
                    from .candidate_review import refresh_cached_watches
                    report['active_coin_watchlist'],report['cached_watch_source_gaps']=refresh_cached_watches(
                        prior_active_coins,pulse,as_of=report['completed_at_utc'])
                report['watch_counts']={'active_unique_coins':len(report['active_coin_watchlist']),
                    'historical_reference_records':len(report['watches']),
                    'historical_unique_coins':len({w['native_symbol'] for w in report['watches']}),
                    'semantics':'ACTIVE_CURRENT_COIN_HYPOTHESES_SEPARATE_FROM_REFERENCE_ARCHIVE'}
                candidates,dispositions=conditional_research(current_reviews,cards,facts,references,
                    as_of=report['completed_at_utc']) if recovery.get('conditional_research_enabled') and not report.get('clock_anomalies') else ([],[])
                # Preserve the deterministic research contract even when the
                # current model workflow has only reviewed a subset.
                all_viable=candidates
                report['research_hypotheses']=[research_hypothesis_summary(row) for row in candidates]
                report['conditional_research_export']=make_export(
                    {**report,'shortlist':all_viable},cards,facts,references,shared_evidence=True)
                from .candidate_review import apply_native_research_advice
                candidates,dispositions,native_comparison=apply_native_research_advice(candidates,dispositions,
                    report.get('consultant',{}),as_of=report['completed_at_utc'])
                report['native_control_comparison']=native_comparison
                report['conditional_research_candidates']=[compact_disposition(row) for row in candidates]
                report['conditional_research_dispositions']=dispositions
                ranked={c['card_id']:c.get('rank') for c in candidates}
                reviewed_ids=set(report.get('consultant',{}).get('reviewed_card_ids',[]))
                current_reviewed=set(native_comparison.get('current_advice_card_ids',()))
                required_reviews={r['card_id'] for r in [*all_viable,*report['shortlist']]}
                report['native_review_coverage']={'required_finalist_card_ids':sorted(required_reviews),
                    'validated_card_ids':sorted(reviewed_ids),'current_validated_card_ids':sorted(current_reviewed),
                    'unreviewed_or_stale_finalist_card_ids':sorted(required_reviews-current_reviewed),
                    'stale_review_card_ids':native_comparison.get('stale_review_card_ids',[]),
                    'complete_for_final_candidates':not bool(required_reviews-current_reviewed),
                    'scope':'CURRENT_PER_CARD_ADVICE; DETERMINISTIC_SOURCE_AND_ADMISSION_GATES_RETAINED'}
                dispositions_by_id={d['card_id']:d for d in dispositions}
                report['candidate_consideration']=[{'card_id':r['card_id'],'native_symbol':r['instrument'],
                    'reference_id':r['reference']['id'],'timeframe':r['reference']['timeframe'],
                    'direction':r['side_hypothesis'],'family':r['primary_family'],'methods':r['method_ids'],
                    'rank':ranked.get(r['card_id']),'ranking_status':'RANKED' if r['card_id'] in ranked else 'UNRANKED_ALTERNATIVE',
                    'reviewed':r['card_id'] in reviewed_ids,
                    'native_review_status':'VALIDATED_CURRENT' if r['card_id'] in current_reviewed else
                        'VALIDATED_EXPIRED' if r['card_id'] in reviewed_ids else 'NOT_REVIEWED',
                    'omission':dispositions_by_id.get(r['card_id']),
                    'next_question':r['analyst_question'],'strongest_rival':r['strongest_rival'],
                    'as_of':r['research_as_of'],'valid_until':r['valid_until'],'trade_authorization':False}
                    for r in all_viable]

                report['conditional_research_policy']={'owner_approved':True,'blueprint_sections':['D82 2.1','D82 3.4','D82 3.8'],
                    'strict_ready_gates_changed':False,'full_method_qualification_changed':False,
                    'trade_authorization':False,'deep_analyst_connected':False}
                report['coverage']['price_observed_symbols']=sorted({n for p in report['packs'] for n in p['evaluated_symbols']})
                report['coverage']['observed_symbols']=sorted({n for p in [*report['packs'],*report['causal_packs']]
                    for n in p['evaluated_symbols']})
                report['coverage']['observed_symbols_scope']='AT_LEAST_ONE_TIME_ACCEPTED_REGISTERED_REMOTE_PRICE_OR_NARROW_CAUSAL_PACK; NOT_FULL_CORE'
                report['coverage']['unobserved_symbols']=sorted(set(report.get('inventory',{}).get('identity_hashes',{}))-
                    set(report['coverage']['observed_symbols']))
                report['coverage']['remote_family_ledger_scope']='REMOTE_FIXED_AGE_NOMINATION_PREDICATES_ONLY'
                report['invalidation_counts']={kind:sum(r.get('invalidation_kind')==kind or
                    r.get('reason')==('REFERENCE_EXPIRED' if kind=='EXPIRY' else 'DELISTED_OR_CHANGED_CONTRACT_IDENTITY')
                    for r in report['invalidations']) for kind in ('EXPIRY','CAUSAL_CONTRADICTION','IDENTITY')}
                report['invalidation_counts']['interpretation']='REFERENCE_OR_HYPOTHESIS_RECORDS; NOT_TRADES_OR_LOSSES'
                from collections import Counter
                report['historical_case_disposition_counts']=dict(Counter(
                    r['disposition'] for r in report.get('historical_case_dispositions',())))
                report['invalidation_counts']['archived_expiry_records']=report['historical_case_disposition_counts'].get('REFERENCE_EXPIRED',0)
                report['invalidation_counts']['archived_contradiction_records']=report['historical_case_disposition_counts'].get('PRIMARY_CAUSAL_CONTRADICTION',0)
            if ai_research is not None:
                from copy import deepcopy
                from .ai_core import (FINAL, REVALIDATION, _select_rows,
                    reconcile)
                from .candidate_review import conditional_research
                file_mode = ai_research.transport == FILE_TRANSPORT
                final_as_of = report['completed_at_utc']
                current_reviews=[review_card(c,facts,[r for r in references if r.native_symbol==c.native_symbol],
                    as_of=final_as_of) for c in cards]
                eligible_conditional,_=conditional_research(current_reviews,cards,facts,references,
                    as_of=final_as_of)
                eligible_conditional=[r for r in eligible_conditional if r['reference']['timeframe'] not in {
                    p['timeframe'] for p in report['causal_packs'] if p['qualification']=='REVOKED_SELECTED_ORACLE_MISMATCH'}]
                control=[r['card_id'] for r in [*report['shortlist'],*report.get('conditional_research_candidates',[])]]
                original_stage=ai_research.status['stages'].get(FINAL,{})
                original_had_shortlist=ai_decisions is not None
                partial_shortlist=bool(original_stage.get('pending_ids'))
                original_selected,original_conditional,original_reconciled=(
                    _select_rows(ai_decisions,shortlist_reviews,shortlist_conditional,original_stage,
                        file_mode=file_mode) if original_had_shortlist else ([],[],[]))
                rollover=False
                final_decisions=ai_decisions
                final_reviews=current_reviews
                final_conditional=eligible_conditional
                valid_ids=None
                final_state='AI_RESEARCH_PARTIAL' if partial_shortlist else None
                final_reason='SHORTLIST_REVIEW_INCOMPLETE' if partial_shortlist else None
                revalidation=None
                if original_had_shortlist and mode=='LIVE':
                    if partial_shortlist:
                        revalidation={'required':False,'status':'NOT_RUN_INCOMPLETE_SHORTLIST',
                            'reason':'SHORTLIST_REVIEW_INCOMPLETE','affected_card_ids':[],
                            'records':[],'unresolved':{},'refreshed':{},'decisions':[]}
                    else:
                        from .revalidation import revalidate_shortlist
                        def revalidation_fetch(n,tf,cutoff):
                            bars,source=api.klines(members[n],timeframe=tf,cutoff=cutoff)
                            validate_bars(bars,cutoff=cutoff,require_current=True)
                            if (bars[0].native_symbol!=n or bars[0].timeframe!=tf
                                    or source.get('native_symbol')!=n or source.get('timeframe')!=tf
                                    or utc(source.get('cutoff'))!=utc(cutoff)):
                                raise ContractError('REVALIDATION_BAR_IDENTITY')
                            run_clock.observe(source['receipt']['received_at_utc'])
                            return bars,source
                        revalidation=revalidate_shortlist(ai_research,shortlist_cards,current_reviews,
                            ai_decisions,facts,references,as_of=final_as_of,mode=mode,
                            context=report['context'],config=config,fetch=revalidation_fetch,
                            members=members,clock=evaluation_time)
                    rollover=bool(revalidation['required'])
                    if rollover:
                        final_as_of=revalidation.get('as_of') or final_as_of
                        report['reconciled_at_utc']=final_as_of
                        if revalidation['status']=='INCOMPLETE':
                            final_decisions=None
                            final_state='AI_REVALIDATION_INCOMPLETE'
                            final_reason=revalidation['reason']
                            valid_ids=None
                        else:
                            final_decisions=revalidation['decisions']
                            final_reviews=revalidation['reviews']
                            final_conditional=[r for r in (revalidation['conditional'] or [])
                                if r['reference']['timeframe'] not in {
                                    p['timeframe'] for p in report['causal_packs']
                                    if p['qualification']=='REVOKED_SELECTED_ORACLE_MISMATCH'}]
                            valid_ids=revalidation['valid_card_ids']
                            if revalidation['status']=='COMPLETE':
                                final_state='AI_RESEARCH_PARTIAL' if partial_shortlist else 'AI_RESEARCH_COMPLETE'
                                final_reason='SHORTLIST_REVIEW_INCOMPLETE' if partial_shortlist else None
                            else:
                                final_state='AI_REVALIDATION_PARTIAL'
                                final_reason=revalidation['reason']
                if rollover:
                    from .screening import closed_cutoff
                    stage=revalidation.get('stage') or {}
                    summary={'required':True,'status':revalidation['status'],
                        'reason':revalidation['reason'],
                        'affected_card_ids':revalidation['affected_card_ids'],
                        'records':revalidation['records'],
                        'unresolved':[{'card_id':cid,'reason':reason}
                            for cid,reason in sorted(revalidation['unresolved'].items())],
                        'refreshed_cards':revalidation['refreshed'],
                        'original_cutoffs':dict(report['frozen_cutoffs']),
                        'current_cutoffs':{tf:closed_cutoff(final_as_of,tf)
                            for tf in ('15m','1h','4h')},
                        'request_evidence_as_of_utc':stage.get('request_evidence_as_of_utc'),
                        'accepted_at_utc':stage.get('revalidation_completed_at_utc'),
                        'decisions':deepcopy(revalidation['revalidation_decisions']),
                        'provider_model':ai_research.status.get('provider_model'),
                        'trade_authorization':False}
                else:
                    summary={'required':False,
                        'status':revalidation.get('status','NOT_REQUIRED') if revalidation else 'NOT_REQUIRED',
                        'reason':revalidation.get('reason') if revalidation else None,
                        'affected_card_ids':revalidation.get('affected_card_ids',[]) if revalidation else [],
                        'records':revalidation.get('records',[]) if revalidation else [],
                        'unresolved':[{'card_id':cid,'reason':reason}
                            for cid,reason in sorted(revalidation.get('unresolved',{}).items())] if revalidation else [],
                        'refreshed_cards':revalidation.get('refreshed',{}) if revalidation else {},
                        'original_cutoffs':dict(report['frozen_cutoffs']),
                        'current_cutoffs':dict(report['frozen_cutoffs']),
                        'provider_model':ai_research.status.get('provider_model'),
                        'trade_authorization':False}
                report['ai_revalidation']=summary
                ai_research.status['revalidation']={k:v for k,v in summary.items()
                    if k!='decisions'}
                report['ai_shortlist_original']={'stage':FINAL,
                    'status':original_stage.get('status'),
                    'request_evidence_as_of_utc':original_stage.get('request_evidence_as_of_utc'),
                    'accepted_at_utc':original_stage.get('completed_at_utc') or report['completed_at_utc'],
                    'frozen_cutoffs':dict(report['frozen_cutoffs']),
                    'decisions':deepcopy(ai_decisions),
                    'reconciliation':deepcopy(original_reconciled),
                    'shortlist':deepcopy([] if partial_shortlist else original_selected),
                    'conditional_research_candidates':deepcopy([] if partial_shortlist else original_conditional),
                    'provisional_handoffs':deepcopy(original_selected if partial_shortlist else []),
                    'provisional_conditional_candidates':deepcopy(original_conditional if partial_shortlist else []),
                    'pending_card_ids':deepcopy(original_stage.get('pending_ids',[])),
                    'current':not rollover,
                    'preservation':('PARTIAL_REVIEW_ONLY' if partial_shortlist else
                        'HISTORICAL_ACCEPTED_SHORTLIST' if rollover else 'CURRENT_ACCEPTED_SHORTLIST'),
                    'trade_authorization':False}
                if partial_shortlist:
                    for item in report['ai_shortlist_original']['reconciliation']:
                        if item.get('disposition')=='SELECTED':
                            item['disposition']='PROVISIONAL_PARTIAL_REVIEW'
                reconcile(report,ai_research,final_decisions,final_reviews,final_conditional,
                    as_of=final_as_of,valid_card_ids=valid_ids,final_state=final_state,
                    final_reason=final_reason,
                    revalidated_from=(revalidation['refreshed'] if rollover else None),
                    unresolved=(revalidation['unresolved'] if rollover else None))
                reconciled=ai_research.status['state']=='AI_RESEARCH_COMPLETE'
                report['ai_shortlist_final_decisions']=deepcopy(final_decisions)
                receipts=[*api.http.receipts,*client.http.receipts]
                durations=sorted(r['elapsed_ms'] for r in receipts)
                report['request_receipts']=receipts
                final_rows=[*report['shortlist'],*report['conditional_research_candidates']]
                final_ids=[r['card_id'] for r in sorted(final_rows,key=lambda r:r['rank'])]
                report['native_control_comparison']={'scope':'AI_COMPARISON_OF_SOURCE_GATED_CANDIDATES',
                    'deterministic_control_card_ids':control,'ai_shortlist_card_ids':final_ids,
                    'ranking_or_membership_changed':control!=final_ids if reconciled else None,
                    'hard_gates_changed':False}
                final_stages=[original_stage]
                if rollover:final_stages.append(ai_research.status['stages'].get(REVALIDATION,{}))
                report['native_review_coverage']={
                    'supplied_final_card_ids':[i for stage in final_stages for i in stage.get('supplied_ids',[])],
                    'validated_card_ids':[r['id'] for stage in final_stages
                        for r in stage.get('reply',{}).get('rows',[])],
                    'pending_card_ids':list(original_stage.get('pending_ids',[])),
                    'omitted_count':sum(stage.get('omitted_count',0) for stage in final_stages),
                    'complete_for_final_candidates':reconciled}
                ai_dispositions={r['card_id']:r for r in ai_research.status['reconciliation']}
                final_rank={cid:index+1 for index,cid in enumerate(final_ids)}
                for candidate in report.get('candidate_consideration',[]):
                    row=ai_dispositions.get(candidate['card_id'])
                    if row is None:continue
                    historical=row['disposition']=='HISTORICAL_REVIEW_ONLY'
                    provisional=(ai_research.status['state']=='AI_RESEARCH_PARTIAL'
                        and 'reasoning' in row)
                    candidate.update(ai_disposition=row['disposition'],
                        reviewed=historical or 'reasoning' in row, native_review_status=(
                            'HISTORICAL_REVIEW_ONLY' if historical else
                            'PROVISIONAL_PARTIAL_REVIEW' if provisional else
                            'AI_COMPARED' if 'reasoning' in row else 'NOT_REVIEWED'))
                    rank=final_rank.get(row['card_id'])
                    if rank is None and row.get('selected_card_id'):
                        rank=final_rank.get(row['selected_card_id'])
                    candidate['rank']=rank
                    candidate['ranking_status']='AI_SELECTED' if rank else 'UNRANKED_ALTERNATIVE'
                failed=next((stage for stage in ai_research.status['stages'].values() if stage.get('reason')),None)
                report['consultant']['status']=ai_research.status['state']
                if failed:
                    report['consultant']['first_error']={'stage':'AI_REASONING','code':failed['reason']}
            if research_exchange is None:
                attach_research_outcomes(report)
                if not cached or cards:report['handoff_export']=make_export(report,cards,facts,references)
                elif not report['shortlist']:
                    report['handoff_export']=make_export(report,(),{},())
            elif 'market_research' not in report:
                report['market_research'] = failed_research(
                    {'category':'RESEARCH_UNAVAILABLE', 'processing_stage':active_phase,
                     'last_completed_operation':last_completed}, report['completed_at_utc'])
            from .measurement_coverage import report_coverage
            report['measurement_coverage']=report_coverage(report)
            mark_stage('final_review_exports_and_report')
            native=report.get('consultant',{}).get('native_receipt',{})
            native_start=native.get('native_started_at_utc');native_end=native.get('native_completed_at_utc')
            batch_receipts=native.get('batch_receipts',[])
            native_trace=sum((utc(r['native_completed_at_utc'])-utc(r['native_started_at_utc'])).total_seconds()
                for r in batch_receipts) if batch_receipts else (
                (utc(native_end)-utc(native_start)).total_seconds() if native_start and native_end else None)
            native_wait=sum(stage.get('native_collector',{}).get('elapsed_seconds',0)
                for stage in report.get('ai_research',{}).get('stages',{}).values())
            file_mode=report.get('ai_research',{}).get('transport')=='FILE_EXCHANGE_V1'
            file_wait=sum(stage.get('file_transport',{}).get('interactive_wait_seconds',0)
                for stage in report.get('ai_research',{}).get('stages',{}).values())
            report['costs']={'http_requests':len(receipts),'response_bytes':sum(r.get('response_bytes') or 0 for r in receipts),
                'request_body_bytes':sum(r.get('request_body_bytes') or 0 for r in receipts),
                'request_url_bytes':sum(r.get('request_url_bytes') or 0 for r in receipts),
                'request_header_bytes':'NOT_MEASURED; PRIVATE_HEADERS_NOT_RETAINED',
                'wall_ms':round((time.monotonic()-wall)*1000),'sum_latency_ms':sum(durations),
                'p50_ms':durations[(len(durations)-1)//2] if durations else None,
                'p95_ms':durations[math.ceil(.95*len(durations))-1] if durations else None,
                'basis_charged_units':None,'quota':'UNKNOWN','sustainable_cadence':'UNQUALIFIED','llm_calls':report['llm_calls'],
                'llm_call_semantics':'COMPLETED_NATIVE_PROVIDER_ASSISTANT_ATTEMPTS_OBSERVED_DURING_OPT_IN_REVIEW; INCOMPLETE_NATIVE_TURNS_UNKNOWN',
                'cached_snapshot_reused':cached,'targeted_kline_calls':api.sample_calls}
            report['costs']['wall_breakdown_seconds']=dict(stage_times)
            report['costs']['deterministic_market_seconds_excluding_interactive_wait']=round(max(0,time.monotonic()-wall-native_wait-file_wait),6)
            if file_mode:
                report['costs']['file_interactive_wait_seconds']=round(file_wait,6)
                report['costs']['llm_call_semantics']='FILE_SUBMISSIONS; MODEL_EXECUTION_NOT_INDEPENDENTLY_OBSERVED'
            report['costs']['native_execution_seconds']=native_trace
            report['costs']['owner_wait_before_native_seconds']=max(0,(utc(native_start)-utc(
                report['consultant']['request_created_at_utc'])).total_seconds()) if native_start else None
            report['costs']['timing_scope']='PERSISTENCE_AND_CLI_PRINT_MEASURED_SEPARATELY; API_LATENCY_IS_INCLUDED_IN_STAGES'
            cpu=os.times()
            report['costs']['process_resources']={'scan_cpu_user_seconds':cpu.user-cpu_start.user,
                'scan_cpu_system_seconds':cpu.system-cpu_start.system,'process_peak_rss_kib':None,
                'scope':'PORTABLE_PROCESS_CPU; PEAK_RSS_NOT_MEASURED'}
            report['costs']['by_provider']={name:{'http_requests':len(rows),
                'response_bytes':sum(r.get('response_bytes') or 0 for r in rows),
                'request_body_bytes':sum(r.get('request_body_bytes') or 0 for r in rows),
                'request_url_bytes':sum(r.get('request_url_bytes') or 0 for r in rows),
                'p50_ms':sorted(r['elapsed_ms'] for r in rows)[(len(rows)-1)//2] if rows else None,
                'p95_ms':sorted(r['elapsed_ms'] for r in rows)[math.ceil(.95*len(rows))-1] if rows else None}
                for name,rows in [('binance',api.http.receipts),('basis',client.http.receipts)]}
            if ordinary:
                from resource import getrusage, RUSAGE_SELF
                usage = getrusage(RUSAGE_SELF)
                report['market_research'].setdefault('resources', {}).update(
                    provider_http=report['costs']['by_provider'], stage_seconds=dict(stage_times),
                    scan_cpu_user_seconds=cpu.user-cpu_start.user,
                    scan_cpu_system_seconds=cpu.system-cpu_start.system,
                    linux_peak_rss_kib=usage.ru_maxrss,
                    binance_weight_meter_observed=any(r.get('binance_used_weight_1m') is not None
                                                     for r in api.http.receipts))
            report['last_verified_observation_cutoffs']=old_cutoffs
            report['run_key']=digest(encode([report.get('cache_key'),report['completed_at_utc'],report['costs']]).encode())
            # Merge event DAG fragments before a single chronological ledger
            # upsert; sibling families must not append earlier events later.
            grouped={}
            for ref,events,hypotheses in bundles:
                item=grouped.setdefault(ref.id,[ref,{},{}])
                for e in events:item[1][e['id']]=e
                for h in hypotheses:item[2][h['id']]=h
            merged_bundles=[(ref,sorted(events.values(),key=lambda e:(utc(e['known_at']),e['id'])),list(hs.values()))
                for ref,events,hs in grouped.values()]
            if offline_graph is not None:
                offline_graph.update(facts=facts, references=references, cards=cards,
                                     reviews=reviews, ledger_bundles=merged_bundles)
            report['run_id']=report['run_key'];report['as_of_utc']=report['completed_at_utc']
            report['parameter_versions']={'interpretation':'d82.1','resource_plan':'6b.1','family_engine':'d82.1',
                'recovery':recovery.get('version'),'current_episode_selection':bool(recovery)}
            body={'schema_version':report['research_shortlist_version'],'run_id':report['run_id'],
                'as_of_utc':report['as_of_utc'],'mode':report['evidence_mode'],'job_id':job_id,
                'source_revisions':{'inventory':report.get('inventory',{}).get('content_sha256'),
                    'capability':report['capability_revision'],'manifest_sha256':digest(MANIFEST.read_bytes()),
                    'source_provenance':report['offline_source_provenance']},'parameter_versions':report['parameter_versions'],
                'shortlist':report['shortlist'],'conditional_research_policy':report.get('conditional_research_policy'),
                'report_sections':{k:k for k in ('near_misses','invalidations','late','not_reviewed_budget',
                    'context','research_coverage','route_coverage','resource_plan','source_faults','clock_anomalies',
                    'time_gaps','question_audit','consumed_obstacles','costs','conditional_research_candidates',
                    'active_coin_watchlist','watch_counts','investigation_funnel','nominee_dispositions',
                    'invalidation_counts','ai_research','research_outcomes','admission_reachability','ai_market_view',
                    'watches','research_hypotheses','consultant') if k in report},
                'trade_authorization':False,'new_orders_created':0}
            if research_exchange is None:
                report['research_shortlist']={**body,'payload_sha256':digest(encode(body).encode())}
            persistence_started=time.monotonic()
            ledger.finish(attempt,report['run_key'],report,bundles=merged_bundles if not cached else (),verified=verified,
                terminals=terminals,crash_hook=crash_hook)
        report['persistence']=ledger.metrics();report['last_verified_observation_cutoffs']=ledger.cutoffs()
        report['persistence']['wall_seconds']=round(time.monotonic()-persistence_started,6)
        report['persistence']['total_wall_seconds']=round(time.monotonic()-wall,6)
        report['output_payload_sha256']=digest(encode({k:v for k,v in report.items() if k not in {'persistence','output_payload_sha256'}}).encode())
        return report
    except Exception as error:
        if ordinary:
            diagnostic = failure_diagnostic(error, 'INTERNAL_RESEARCH', active_phase,
                                            last_completed_operation=last_completed)
            report['market_research'] = failed_research(diagnostic, clock())
            return report
        stages=(getattr(ai_research,'status',{}) or {}).get('stages',{}) if ai_research is not None else {}
        has_accepted_file_stage=(getattr(ai_research,'transport',None)=='FILE_EXCHANGE_V1'
            and any(isinstance(stage,dict) and bool(stage.get('accepted')) and isinstance(stage.get('reply'),dict)
                    for stage in stages.values()))
        if not has_accepted_file_stage:
            raise
        phase = last_completed or active_phase
        diagnostic = failure_diagnostic(error, 'INTERNAL_RESEARCH', phase)
        report['ai_research']=ai_research.status
        shortlist_stage=stages.get('SHORTLIST',{})
        discovery_stage=stages.get('DISCOVERY',{})
        report['partial_research_preserved']={
            'status':'FAILED_AFTER_ACCEPTED_AI_STAGE; CURRENT_ADMISSION_NOT_RECONCILED',
            'processing_stage':phase,
            'accepted_discovery_reply':discovery_stage.get('reply'),
            'completed_investigations':ai_research.status.get('investigations',[]),
            'accepted_shortlist_reply':shortlist_stage.get('reply'),
            'accepted_shortlist_rows':shortlist_stage.get('accepted_rows',
                shortlist_stage.get('reply',{}).get('rows',[]) if isinstance(shortlist_stage.get('reply'),dict) else []),
            'cards':[asdict(card) for card in cards],
            'reviews_before_failure':reviews,
            'review_snapshot_scope':'PRE_FAILURE; NOT_FINAL_CURRENT_ADMISSION',
            'current_handoff_admission':'NOT_ESTABLISHED',
            'trade_authorization':False}
        report['state']='FAILED'
        report['execution_status']='FAILED'
        report['failure_reason']='RUNNER_DEPENDENCY_OR_STORAGE_UNAVAILABLE'
        report['failure_diagnostic']=diagnostic
        report['trade_authorization']=False
        raise ResearchExecutionFailure(report,diagnostic) from error
    finally:ledger.close()


def compact_disposition(row):
    from .structures import reference_summary
    omit={'formation_contract','source_coverage','events','calculation_dependency_ids'}
    summary={k:v for k,v in row.items() if k not in omit}
    if 'reference' in row:summary['reference']=reference_summary(row['reference'])
    events=row.get('events',())
    summary.update(ordered_event_ids=[e['id'] for e in events],
        last_event={k:v for k,v in events[-1].items() if k in
            {'id','kind','known_at','available_at','source_ids'}} if events else None,
        source_hashes=sorted({v['response_hash'] for v in row.get('source_coverage',{}).values()}),
        source_graph='ATOMIC_RESEARCH_LEDGER; ORIGINAL_SELECTED_SOURCE_HASHES')
    return summary


def research_hypothesis_summary(row):
    from .structures import reference_summary
    # The export retains the full typed evidence graph under the same card ID.
    requested=('card_id','instrument','scope','mode','stage','strict_admission_stage','primary_family',
        'method_ids','reference','side_hypothesis','formation_maturity','chronology_scope','valid_until',
        'event_window','event_age_seconds','distance_atr_at_verification','distance_price_scope',
        'supporting_evidence_ids','invalidating_event_ids','shared_evidence_roots','strongest_rival',
        'null_rival','decision_changing_questions','invalidating_evidence','first_knowing_time',
        'research_room','economics','research_as_of','source_qualification','missing_evidence',
        'current_price','current_spread_bps','independent_confirmation_count','trade_authorization')
    summary={key:row[key] for key in requested}
    summary['reference']=reference_summary(summary['reference'])
    summary['supporting_event_ids']=next(h['supporting_ids'] for h in row['hypotheses']
        if h['family']==row['primary_family'])
    return summary


def attach_research_outcomes(report):
    """Present the four stage-appropriate research outcomes without promoting any.

    This is a reporting projection over existing deterministic reviews and the
    accepted model interpretation. It does not create a gate, rank, or handoff.
    """
    reviewed = {}
    for field in ('shortlist', 'near_misses', 'watches', 'invalidations', 'late'):
        for row in report.get(field, ()):
            if isinstance(row, dict) and isinstance(row.get('review'), dict):
                reviewed.setdefault(row['review'].get('card_id'), row['review'])
            elif isinstance(row, dict) and row.get('card_id'):
                reviewed.setdefault(row['card_id'], row)
    for row in report.get('conditional_research_candidates', ()):
        if isinstance(row, dict) and row.get('card_id'):
            reviewed.setdefault(row['card_id'], row)

    def finding(row):
        reasoning = row.get('ai_reasoning') if isinstance(row.get('ai_reasoning'), dict) else {}
        room = row.get('research_room', row.get('room', {}))
        primary = row.get('primary_family')
        rival = reasoning.get('rival') or (
            (row.get('strongest_rival') or {}).get('family')
            if isinstance(row.get('strongest_rival'), dict) else None)
        references = row.get('reference') or {}
        return {
            'card_id': row.get('card_id'),
            'instrument': row.get('instrument'),
            'timeframe': references.get('timeframe') or row.get('timeframe'),
            'reference_id': references.get('id'),
            'primary_family': primary,
            'direction': row.get('side_hypothesis'),
            'stage': row.get('stage'),
            'reading': reasoning.get('summary') or row.get('reason_code') or 'INTERPRETATION_NOT_AVAILABLE',
            'rival': rival,
            'rival_verdict': reasoning.get('rival_verdict') or 'UNRESOLVED',
            'supporting_evidence_ids': list(row.get('supporting_evidence_ids', ()))[:4],
            'contradicting_event_ids': list(row.get('invalidating_event_ids', ()))[:4],
            'room_status': room.get('status'),
            'room_reason': room.get('reason'),
            'economics_status': (row.get('economics') or {}).get('status'),
            'qualification': row.get('qualification'),
            'interpretation_status': ('MODEL_INTERPRETATION' if reasoning
                                      else 'DETERMINISTIC_REVIEW_ONLY'),
            'trade_authorization': False,
        }

    findings = [finding(row) for row in reviewed.values()]
    developing_stages = {'EARLY', 'DEVELOPING', 'APPROACHING_DECISION'}
    developing = [item for item in findings if item['stage'] in developing_stages]
    qualified = [item for item in findings if item['card_id'] in {
        row.get('card_id') for row in report.get('shortlist', ())
        if row.get('stage') in {'READY_FOR_DEEP', 'FAST_WITH_ROOM'}}]
    conditional = [item for item in findings if item['card_id'] in {
        row.get('card_id') for row in report.get('conditional_research_candidates', ())}]
    watches = [item for item in findings if item['stage'] in
               {'PREMATURE', 'EARLY', 'DEVELOPING', 'APPROACHING_DECISION', 'UNKNOWN'}]
    rejected = [item for item in findings if item['stage'] in {'LATE', 'INVALIDATED'}]
    investigations = report.get('ai_research', {}).get('investigations', ())
    answered = {'SUPPORTED', 'CONTRADICTED', 'AI_INTERPRETED_SUPPORTED',
                'AI_INTERPRETED_CONTRADICTED'}
    resolved = []
    partially_answered = []
    unresolved = []
    for item in investigations:
        outcome = item.get('analytical_resolution') or 'UNRESOLVED'
        if outcome in answered:
            continue
        hypothesis = item.get('hypothesis', {})
        question = {
            'question_id': item.get('question_id'),
            'card_id': hypothesis.get('row_id'),
            'instrument': item.get('native_symbol'),
            'timeframe': item.get('timeframe'),
            'need': hypothesis.get('objective'),
            'question': hypothesis.get('question'),
            'outcome': outcome,
            'source_status': item.get('status'),
            'reason': item.get('reason') or item.get('remaining_uncertainty'),
            'future_requirement': hypothesis.get('expiry'),
            'trade_authorization': False,
        }
        if outcome == 'AI_INTERPRETED_PARTIALLY_ANSWERED':
            partially_answered.append(question)
        elif outcome == 'NO_LONGER_MATERIAL':
            resolved.append(question)
        else:
            unresolved.append(question)
    limitations = list(report.get('source_faults', ()))
    for row in reviewed.values():
        for missing in (*(row.get('missing_necessary_inputs') or ()),
                        *(row.get('missing_evidence') or ())):
            limitations.append({'phase': 'review', 'card_id': row.get('card_id'),
                                'code': missing})
    strict_economics = {
        'reachable': False,
        'reason': 'STRICT_ECONOMICS_UNREACHABLE_WITH_CURRENT_QUALIFIED_INPUTS',
        'detail': ('Fee, extra-slippage and funding-bound facts are declared '
                   'research scenarios, and a favorable result is therefore '
                   'downgraded to ECONOMICS_CONDITIONAL_RESEARCH_SCENARIO. '
                   'No observed execution-cost producer currently changes that.'),
        'declared_scenarios_remain_labelled': True,
    }
    report['admission_reachability'] = {'strict_economics': strict_economics,
        'strict_ready_requires_observed_favorable_economics': True,
        'conditional_research_available': True,
        'trade_authorization': False}
    report['research_outcomes'] = {
        'market_findings': findings,
        'developing_opportunities': developing,
        'conditional_research_candidates': conditional,
        'qualified_research_candidates': qualified,
        'watch_situations': watches,
        'rejected_interpretations': rejected,
        'resolved_questions': resolved,
        'partially_answered_questions': partially_answered,
        'unresolved_questions': unresolved,
        'evidence_limitations': limitations,
        'source_failures': list(report.get('source_faults', ())),
        'counts': {
            'reviewed_cards': len(findings),
            'market_findings': len(findings),
            'developing_opportunities': len(developing),
            'conditional_research_candidates': len(conditional),
            'qualified_research_candidates': len(qualified),
            'watch_situations': len(watches),
            'rejected_interpretations': len(rejected),
            'resolved_questions': len(resolved),
            'partially_answered_questions': len(partially_answered),
            'unresolved_questions': len(unresolved),
        },
        'scope': ('REPORTING_PROJECTION_OVER_DETERMINISTIC_REVIEWS; '
                  'MODEL_SUMMARIES_ARE_INTERPRETATION_NOT_CERTIFICATION'),
        'trade_authorization': False,
    }
    return report['research_outcomes']


def research_summary(report):
    """Small operator view; full source citations remain in JSON/SQLite."""
    from .contracts import number
    lines=[f"OpenBot Market Researcher — {report['release_status']} ({report['mode']})",
        f"Eligible contracts: {report['coverage']['eligible_contracts']}; strict handoffs: {len(report['shortlist'])}; conditional research candidates: {len(report.get('conditional_research_candidates',()))}"]
    if report.get('completed_at_utc'):lines[0]+=' | As of '+report['completed_at_utc']
    view = report.get('ai_market_view')
    if isinstance(view, dict) and view.get('reading'):
        lines.append('Market view: '+str(view['reading'])+
            f" ({len(view.get('citations', ()))} cited evidence item(s))")
    outcomes = report.get('research_outcomes') or {}
    counts = outcomes.get('counts') or {}
    if counts:
        lines.append('Research outcomes: '
            f"{counts.get('qualified_research_candidates', 0)} strict qualified, "
            f"{counts.get('conditional_research_candidates', 0)} conditional, "
            f"{counts.get('developing_opportunities', 0)} developing/watch findings, "
            f"{counts.get('partially_answered_questions', 0)} partly answered, "
            f"{counts.get('unresolved_questions', 0)} unresolved questions.")
        for label, key in (('Qualified', 'qualified_research_candidates'),
                           ('Conditional research', 'conditional_research_candidates'),
                           ('Developing', 'developing_opportunities')):
            for item in (outcomes.get(key) or ())[:4]:
                lines.append(f"  {label}: {item.get('instrument')} {item.get('timeframe') or ''} "
                    f"{item.get('primary_family') or ''} | {item.get('reading')} "
                    f"(rival {item.get('rival') or 'UNKNOWN'}: {item.get('rival_verdict')})")
        unresolved = outcomes.get('unresolved_questions') or ()
        if unresolved:
            lines.append('  Unresolved questions: '+', '.join(
                f"{row.get('question_id')} {row.get('outcome')}" for row in unresolved[:5]))
    strict = ((report.get('admission_reachability') or {}).get('strict_economics') or {})
    if strict and not strict.get('reachable'):
        lines.append('Strict economics: '+strict.get('reason', 'UNREACHABLE')
            +'; conditional research remains available and labelled.')
    for p in report['packs']:
        lines.append(f"{p['timeframe']}: {len(p['column_ids'])} remote precursors; requested {p['requested']}, price evaluated {p['evaluated']}, returned {p['returned']}, missing {p['missing']}, failed {p['failed']}")
        if 'quote_rvol32' in p['per_formula']:
            q=p['per_formula']['quote_rvol32'];lines.append(f"  Quote RVOL {'NOT_REQUESTED' if not q['requested'] else 'REQUESTED'}; evaluated {q['evaluated']}/{q['requested']} requested ({q['eligible']} eligible); deferred {q.get('not_requested',0)}, unavailable {q.get('unavailable',0)}, requested failures {q['failed'] if q['requested'] else 0}")
    for p in report.get('causal_packs',()):
        lines.append(f"{p['timeframe']} causal nomination templates: evaluated {p['evaluated']}/{p['requested']} requested ({p['eligible_contracts']} eligible); requested-but-absent {p['missing']}; deferred {len(p.get('not_requested_symbols',()))}; full-method coverage remains partial")
    lines.append(f"Active watch coins: {len(report.get('active_coin_watchlist',()))}; historical watch reference records: {len(report['watches'])}; near misses: {len(report['near_misses'])}; expired/contradicted records: {len(report['invalidations'])}; not reviewed within budget: {len(report['not_reviewed_budget'])}")
    if report.get('investigation_funnel'):
        lines.append(f"Structurally investigated non-context coins: {report['investigation_funnel']['actual_non_context_alt_count']}; protected audit and operational capacity are separate.")
    lines.append(f"Unobserved gaps: {len(report['time_gaps'])}; HTTP calls: {report['costs']['http_requests']}; bytes: {report['costs']['response_bytes']}; wall: {report['costs']['wall_ms']/1000:.1f}s")
    if report.get('consultant',{}).get('status') not in {None,'LLM_DISABLED_NO_APPROVED_PROVIDER'}:
        if report.get('ai_research',{}).get('transport') == 'FILE_EXCHANGE_V1':
            lines.append(f"File exchange: {report['consultant']['status']}; submitted decisions validated; model execution is not independently verified.")
        else:
            lines.append(f"Native review: {report['consultant']['status']}; validated cards: {report['consultant'].get('accepted',0)}; observed model attempts this scan: {report.get('llm_calls',0)}.")
    if report.get('ai_research'):
        ai=report['ai_research']
        lines.append(f"AI research {ai['state']}; stages " + ', '.join(
            f"{name} {stage['status']}" for name,stage in ai['stages'].items()))
        discovery=ai['stages'].get('DISCOVERY',{}); final=ai['stages'].get('SHORTLIST',{})
        revalidation=ai['stages'].get('REVALIDATION',{})
        lines.append(f"AI evidence: {len(discovery.get('supplied_ids',()))} discovery observations; "
            f"{discovery.get('accepted',0)} hypotheses; {len(ai.get('investigations',()))} investigations; "
            f"{final.get('dossier_count',0)} dossiers and {final.get('accepted',0)}/{len(final.get('supplied_ids',()))} validated shortlist cards.")
        if 'omitted_count' in discovery:
            lines.append(f"Discovery packet omitted {discovery['omitted_count']} observed symbol-timeframes.")
        if 'omitted_count' in final:
            lines.append(f"Shortlist packet omitted {final['omitted_count']} cards from reviewer comparison.")
        if discovery.get('accepted', 0) or final.get('accepted', 0):
            lines.append("Reviewer hypotheses and decisions are interpretations. Historical formation and "
                         "continuity depend on the ordered evidence for the exact frozen reference.")
        investigations = ai.get('investigations', ())
        if investigations:
            verified = sum(row.get('status') in {'VERIFIED_SOURCE_OBSERVATION', 'VERIFIED_POINT_OBSERVATION'}
                           for row in investigations)
            pending = sum(row.get('analytical_resolution') == 'INTERPRETATION_PENDING' for row in investigations)
            without_observation = len(investigations) - verified
            mismatches = sum(row.get('reference_correspondence') == 'DIFFERENT_REFERENCE'
                             for row in investigations)
            lines.append(f"Investigations: {verified}/{len(investigations)} verified source observations; "
                         f"pending analytical interpretations: {pending}; "
                         f"investigations without returned observations: {without_observation}.")
            if mismatches:
                lines.append(f"Investigations still unresolved after a different-reference observation: {mismatches}.")
            if 'investigation_answers' in final:
                answers = final['investigation_answers']
                groups = (
                    (('SUPPORTED',), 'supported'),
                    (('AI_INTERPRETED_SUPPORTED',), 'model-interpreted as supported'),
                    (('CONTRADICTED',), 'contradicted'),
                    (('AI_INTERPRETED_CONTRADICTED',), 'model-interpreted as contradicted'),
                    (('PARTIALLY_ANSWERED', 'AI_INTERPRETED_PARTIALLY_ANSWERED'), 'partly answered'),
                    (('UNRESOLVED_SOURCE',), 'source unavailable'),
                    (('UNRESOLVED_FUTURE',), 'future observation needed'),
                    (('NO_LONGER_MATERIAL',), 'no longer material'),
                    (('UNRESOLVED',), 'unresolved'),
                )
                counts = [f"{sum(row.get('outcome') in values for row in answers)} {label}"
                          for values, label in groups
                          if any(row.get('outcome') in values for row in answers)]
                if counts:
                    lines.append('Shortlist investigation answers: ' + ', '.join(counts) + '.')
        attributions = final.get('contradiction_attributions', ())
        if attributions:
            other = sum(bool(row['contradicted_families']) and
                        row['interpretation'] not in row['contradicted_families'] for row in attributions)
            unknown = sum(not row['contradicted_families'] for row in attributions)
            lines.append(f"Shortlist contradiction citations: {other} target another family; "
                         f"{unknown} have no explicit target in the supplied card.")
        snapshot=ai.get('snapshot_research')
        if snapshot and not ai['current_market_interpretation']:
            completion='complete' if snapshot['complete'] else 'incomplete'
            lines.append(f"Snapshot research {completion} as of {snapshot['evidence_as_of_utc']}.")
            freshness=snapshot.get('current_market_freshness')
            if freshness:
                lines.append(f"Current-market findings withheld ({freshness['reason']}).")
                if freshness['reason']=='CLOSED_CUTOFF_CHANGED':
                    for timeframe, original in snapshot['frozen_cutoffs'].items():
                        subsequent=freshness['closed_cutoffs'][timeframe]
                        if original!=subsequent:
                            lines.append(f"  {timeframe} closed cutoff advanced from {original} to {subsequent}.")
            lines.append("Subsequent applicability unknown. No later observations were evaluated for these findings.")
        if revalidation:
            lines.append(f"Cutoff revalidation: {revalidation.get('status')}; "
                f"{revalidation.get('revalidated',0)} refreshed cards; "
                f"{len(ai.get('revalidation',{}).get('unresolved',()))} unresolved.")
    if report.get('basis_authentication'):
        lines.append('Basis authentication: '+report['basis_authentication']['mode']+'; account quota not independently verified.')
    fault=report.get('consultant',{}).get('first_error')
    if fault:lines.append(f"Review incomplete or recovered fault: {fault['stage']} / {fault['code']}")
    for r in report.get('conditional_research_candidates',()):
        ref=r['reference'];room=r['research_room']
        primary=next((h for h in r.get('hypotheses',()) if h['family']==r['primary_family']),{})
        supporting=set(primary.get('supporting_ids',()))
        observed=[e['kind'] for e in r.get('events',()) if e['id'] in supporting]
        if observed:lines.append('  Observed sequence: '+' → '.join(observed[-3:]))
        lines.append(f"#{r.get('rank','?')} {r['instrument']} {r['side_hypothesis']} {ref['timeframe']} / {r['primary_family']} — CONDITIONAL_RESEARCH_ONLY")
        distance=r.get('distance_atr_at_verification')
        distance_text=f'{number(distance):.2f} ATR' if distance is not None else 'unknown'
        lines.append(f"  Zone {ref['lo']}–{ref['hi']}; distance {distance_text}; {room['status']}"+
            (f" ({number(room['room_bps']):.1f} bps to {room['level']})" if room.get('room_bps') is not None else f": {room['reason']}"))
        rival=r['strongest_rival'];rival=rival.get('family','UNKNOWN') if isinstance(rival,dict) else rival
        questions={'SOURCE_GAP':'Resolve the named missing inputs before strengthening this thesis',
            'FIRST_OBSTACLE':'Verify the first same-coin opposing obstacle and its lifecycle',
            'NEXT_CLOSED_RESPONSE':'Check the next completed candle against this frozen zone',
            'SAME_REFERENCE_RIVAL':'Discriminate the supplied rivals at the original reference'}
        lines.append(f"  Methods: {', '.join(r['method_ids'])}; reasoning: {r.get('reasoning_status','DETERMINISTIC_ONLY')}; valid until: {r.get('valid_until','UNKNOWN')}")
        lines.append(f"  Rival: {rival}; next: {questions.get(r['analyst_question'],r['analyst_question'])}")
        if r.get('current_price'):
            point=r['current_price']
            lines.append(f"  Price {point['value']} at {point['source_time']}.")
        if r.get('current_spread_bps'):
            lines.append(f"  Observed spread {number(r['current_spread_bps']['value']):.2f} bps.")
        event_ids=set(r.get('necessary_sequence_event_ids',()))
        events=[e for e in r.get('events',()) if not event_ids or e['id'] in event_ids]
        if events:lines.append('  Sequence: '+' → '.join(e['kind']+'@'+e['known_at'] for e in events[-3:]))
        lines.append('  Evidence: '+', '.join(r['supporting_evidence_ids'][:2])+f"; reference expires {r['expiry']}; trade_authorization=false")
        lines.append('  Missing: '+', '.join(r.get('missing_evidence',())[:5]))
    if report.get('active_coin_watchlist'):
        lines.append('Active coins: '+', '.join(w['native_symbol'] for w in report['active_coin_watchlist']))
    timing=report.get('costs',{})
    if timing.get('deterministic_market_seconds_excluding_interactive_wait') is not None:
        if report.get('ai_research',{}).get('transport') == 'FILE_EXCHANGE_V1':
            lines.append(f"Market/analysis: {timing['deterministic_market_seconds_excluding_interactive_wait']:.1f}s; file review wait: {timing.get('file_interactive_wait_seconds',0):.1f}s.")
        else:
            lines.append(f"Market/analysis: {timing['deterministic_market_seconds_excluding_interactive_wait']:.1f}s; owner/native wait+import: {timing['wall_breakdown_seconds'].get('owner_and_native_wait_and_answer_import',0):.1f}s; native execution: {timing.get('native_execution_seconds')}s.")
    if report.get('reuse'):lines.append('Reused unchanged closed-bar evidence; refreshed official inventory and current economics.')
    if not report['shortlist'] and not report.get('conditional_research_candidates'):lines.append('No research handoff under the observed evidence and gates. This does not establish that no opportunities exist.')
    lines.append('Full CORE/all-method coverage remains unqualified; narrow causal templates and selected public depth/OI are separate. Read-only; no orders or scheduling.')
    if report['source_faults']:lines.append('Source faults: '+', '.join(f['code'] for f in report['source_faults']))
    return '\n'.join(lines)


def watch_summary(report):
    from .contracts import number
    lines=[f"Active watch coins — as of {report['completed_at_utc']}; trade_authorization=false"]
    for w in report.get('active_coin_watchlist',()):
        p=w['primary'];ref=p['reference']
        distance=p.get('distance_atr_at_verification')
        distance_text=f'{number(distance):.2f} ATR' if distance is not None else 'distance unknown'
        lines.append(f"#{w['rank']} {w['native_symbol']} {p['side_hypothesis']} {ref['timeframe']} {p['primary_family']} / {p['stage']}; {distance_text} from {ref['lo']}–{ref['hi']}; next: {p['trigger_to_investigate']}")
    lines.append(f"{len(report.get('active_coin_watchlist',()))} active unique coins; {len(report['watches'])} archived reference records.")
    return '\n'.join(lines)


def coverage_summary(report):
    from collections import Counter
    lines=[f"Coverage — {report['completed_at_utc']}; eligible {report['coverage']['eligible_contracts']}"]
    for p in report['packs']:
        lines.append(f"{p['timeframe']} cutoff {p['cutoff_utc']}: considered {p.get('selected_for_current_screen_count')}; requested {p['requested']}; returned {p['returned']}; timestamp-qualified/evaluated {p['evaluated']}; requested absent {p['missing']}; deferred {p.get('not_requested',0)}; rejected {p['failed']}; unsupported {len(p.get('unsupported_symbols',()))}")
    price_packs = [pack for pack in report['packs'] if 'evaluated_symbols' in pack]
    if price_packs and len(price_packs) == len(report['packs']):
        observed = {(symbol, pack['timeframe']) for pack in price_packs for symbol in pack['evaluated_symbols']}
        lines.append(f"Price coverage: {len({symbol for symbol, _ in observed})} unique contracts "
                     f"across {len(observed)} observed symbol-timeframes.")
    lines.append('Nominees: '+str(dict(Counter(x['disposition'] for x in report.get('nominee_dispositions',())))))
    lines.append(f"Investigated alts {report.get('investigation_funnel',{}).get('actual_non_context_alt_count',0)}; conditional {len(report.get('conditional_research_candidates',()))}; strict READY {len(report['shortlist'])}.")
    lines.append('All F1–F9/M01–M31 retained. M14/M15 definition-pending; true profile/footprint/executed absorption/liquidations, dated sectors and catalysts require actual sources. Full per-method results: show coverage --json.')
    return '\n'.join(lines)
