"""Small stdio JSON-RPC MCP adapter. No server networking or autonomous execution.
Usage: python c03_mcp.py --config /operator/run.json
"""
import argparse
import inspect
import json
import math
import re
import sys
import time
from pathlib import Path
from c03_research import Research

RETIRED_TOOLS=frozenset(('basis_specialist','basis_schema','basis_batch','basis_profile'))
HIDDEN_COMPAT_TOOLS=frozenset(('basis_health',))

O={'type':'object'}; A={'type':'array'}; S={'type':'string'}; I={'type':'integer'}; B={'type':'boolean'}
STRINGS={'type':'array','items':S}; INTS={'type':'array','items':I}

_SECRET_PATTERNS=(
    re.compile(r'Bearer\s+[A-Za-z0-9._\-+/=]{8,}',re.I),
    re.compile(r'(?:api[_-]?key|token|secret|authorization)\s*[:=]\s*["\']?[^\s"\',;}{]{6,}',re.I),
    re.compile(r'[A-Za-z]:\\Users\\[^\s"\',;}{]+',re.I),
    re.compile(r'(?:/Users/|/home/)[^\s"\',;}{]+'),
)


def sanitize_error_message(msg,max_len=200,secrets=()):
    """Strip secrets, auth tokens, and private host paths, and bound length for trace telemetry."""
    s=str(msg or '').replace('\r',' ').replace('\n',' ').strip()
    for sec in secrets:
        if sec and isinstance(sec,str):
            s=s.replace(sec,'[REDACTED]')
    for pat in _SECRET_PATTERNS:
        s=pat.sub('[REDACTED]',s)
    s=re.sub(r'\s+',' ',s)
    if len(s)>max_len:
        return s[:max(0,max_len-3)]+'...'
    return s


TOOL_EXAMPLES={
    'inspect_result_table':'{"handle":"<32hex>","columns":["symbol","values.ret4_16_pct"],"filters":[{"column":"values.rrp4_32","op":"lte","value":25}],"sort":[{"column":"values.ret4_16_pct","direction":"desc"}],"limit":20}',
    'run_local_python':'{"lanes":["4h","1h"],"markets":["futures"],"snapshot_kinds":["ticker24h"],"positioning":[{"kind":"oi","period":"1h","limit":48}],"code":"result={s:{\'status\':\'evaluated\',\'rrp\':core.rolling_range_percentile(data[s][\'4h\'],32,past_only=True,tie_mode=\'midrank\')[\'percentile\']} for s in data}"}',
    'render_report':'{"markdown":"...","independent_discovery":{"status":"completed","method_or_query":"closed-evidence comparisons","material_findings":[],"evidence_handles":["<32hex>"],"shortlisted_symbols":[],"comparative_decisions":[],"no_investigation_reason":"no material lead after comparison"}}',
    'batch_measure':'{"lane":"4h","measurements":[{"op":"frozen_range_chronology","as":"frc","args":{"ref_bars":24,"obs_bars":8}}]}',
    'directional_references':'{"target_lane":"15m","reference_lanes":["4h","1h"],"atr_length":14,"atr_lane":"1h","k":3}',
    'positioning':'{"symbol":"BTCUSDT","kind":"oi","period":"4h","limit":16}',
    'batch_positioning':'{"kind":"oi","period":"4h","limit":16}',
    'history':'{"symbol":"BTCUSDT","lane":"1h","limit":24,"market":"futures"}',
    'snapshot_table':'{"kind":"ticker24h","symbols":["BTCUSDT","ETHUSDT"]}',
    'native_l2_depth':'{"symbol":"BTCUSDT","limit":100,"notionals_usd":[10000,100000],"operating_size_usd":25000}',
    'targeted_positioning':'{"symbols":["BTCUSDT","ETHUSDT"],"period":"4h","limit":48,"fetch":true}',
    'collector_cards':'{"symbols":["BTCUSDT"],"lane":"profile","start_ms":1734825600000,"end_ms":1734829200000,"detail":false}',
    'collector_market':'{"start_ms":1734825600000,"end_ms":1734829200000,"symbols":["BTCUSDT","ETHUSDT"]}',
    'candidate_dossier':'{"symbol":"BTCUSDT","lane":"1h","vp_bins":24,"delta_window":32}',
    'batch_candidate_bundle':'{"symbols":["BTCUSDT","ETHUSDT"],"period":"4h","positioning_limit":48,"include_l2":true,"notionals_usd":[10000,100000],"collector_lane":"profile","collector_start_ms":1734825600000,"collector_end_ms":1734829200000}',
    'v4_primitives':'{"op":"flow_breadth","handle":"<collector flow result handle>"}',
    'opportunity_discovery':'{"preview_per_group":3,"profile_handle":"<frozen-profile-handle>","flow_handles":["<closed-1h-flow-handle>"]}',
    'candidate_correlation_matrix':'{"symbols":["BTCUSDT","ETHUSDT"],"lane":"1h","lookback":48,"min_overlap":16}',
    'query_market_structure':'{"lanes":["1h","4h"],"sequence":{"lane":"1h","events":[{"kind":"range_excursion","direction":"down"},{"kind":"reference_reclaim","direction":"up"}],"same_reference":true,"max_span_bars":6},"limit":20}',
}

def schema(required,properties):return {'type':'object','properties':properties,'required':required,'additionalProperties':False}

TOOLS={
'opportunity_discovery':('Compare eligible futures within closed-evidence families. Read family coverage, allowed directions and cross-lane/family preview comparisons. Page consequential rows beyond the preview; within-slice comparison_order preserves equal ranks. Reuse profile_handle ending before the interaction bar and flow_handles covering exact latest closed 15m/1h/4h price windows for targeted Collector V4 comparisons. Verify liquidity and alternatives before promotion.',schema([],{'preview_per_group':I,'profile_handle':S,'flow_handles':STRINGS})),
'capabilities':('Actual operation signatures, units and enabled capabilities.',schema([],{})),
'context':('Compact staged C01/C02 identity, sealed C02 context for the handover, and evidence coverage. Read a specific narrative page with context_text only if needed.',schema([],{'include_text':B})),
'context_text':('Read staged market_context, c02_output, c02_anticipation, c01_v131_context, c02_digest_sanitized or c01_catalyst_freshness narrative in newline-normalized character pages (raw hash preserved). Follow next_offset; read once and reuse.',schema(['name'],{'name':S,'offset':I,'limit':I})),
'read_resource':('Read approved intellectual resource by exact name. Load static mission/shared and C03 guidance as enabled by evaluation arm; optional lenses/examples only when useful.',schema(['name'],{'name':S})),
'evidence_summary':('Validated history coverage and indexed source availability, separate from narrative; no network.',schema([],{})),
'inventory':('Explicit per-symbol, per-lane retained evidence depth, freshness, availability and coverage; full handle retained.',schema([],{'symbols':STRINGS,'lanes':STRINGS,'markets':STRINGS})),
'batch_measure':('Apply chosen existing math operations to a population on one lane; omit symbols for all authorized instruments; measurements=[{"op":"returns_at","as":"move","args":{"n":16}}]. Read capabilities for actual signatures. No fixed filters.',schema(['lane','measurements'],{'lane':S,'measurements':{'type':'array','items':{'type':'object','required':['op'],'properties':{'op':S,'as':S,'args':O},'additionalProperties':False}},'symbols':STRINGS,'market':S})),
'population':('C01 matched-window distributions and per-symbol measurements at selected offsets; transitions for consecutive requested offsets.',schema(['lane','window_intervals'],{'lane':S,'window_intervals':I,'offsets':INTS,'benchmark':S,'symbols':STRINGS})),
'inspect_result_table':('Read full retained handle by selected flattened columns (or nested dict prefix), AND filters [{column,op,value}] (or unambiguous {col:val}/{col:{op:val}}/{col:{op,value}} dict), optional symbols=[...], sort (column string, {column,direction}, or list; or sort_by), distributions (numeric quantiles or boolean counts), bounded multi-slice slices=[{name,filters,sort,columns,limit}], and pagination. Operators eq/ne/in/gt/gte/lt/lte/is_null/not_null (aliases ==,!=,>,>=,<,<=). Compact format omits repeated full schema; include_schema=true restores it. Default byte-aware pagination may return fewer rows; max_bytes=0 disables.',schema(['handle'],{'handle':S,'columns':STRINGS,'filters':{'anyOf':[A,O]},'sort':{'anyOf':[S,O,A]},'sort_by':S,'descending':B,'symbols':STRINGS,'slices':{'type':'array','items':O},'offset':I,'limit':I,'format':{'type':'string','enum':['json','markdown','compact']},'distributions':STRINGS,'max_bytes':I,'include_schema':B})),
'history':('Inspect validated closed OHLCV/taker rows by symbol and lane; offset counts backward from latest.',schema(['symbol','lane'],{'symbol':S,'lane':S,'offset':I,'limit':I,'market':S})),
'join_results':('Join handles with one row per symbol; cross-lane columns remain explicitly separate and missingness preserved.',schema(['handles'],{'handles':STRINGS,'symbols':STRINGS})),
'cross_lane_distance':('Bind a retained per-symbol reference price/availability (and optional ATR) by exact field path, e.g. measurements.swing.last_high.price, to a newer target-lane close. Not an obstacle-room claim. Cross-market distances include spot/futures basis; ATR must be available at the target observation.',schema(['handle','target_lane','price_field','available_field'],{'handle':S,'target_lane':S,'price_field':S,'available_field':S,'atr_field':S,'symbols':STRINGS,'target_market':S})),
'directional_references':('Causal swing geometry: target_lane sets price observation; reference_lanes set pivot sources; atr_lane optionally selects volatility scale (requires atr_length). reference_count optionally returns distinct prices. No proved unobstructed room.',schema(['target_lane','reference_lanes'],{'target_lane':S,'reference_lanes':STRINGS,'k':I,'lookback_bars':I,'symbols':STRINGS,'atr_length':I,'atr_lane':S,'reference_count':I})),
'run_local_python':('Only if capabilities reports enabled: isolated pure Python on data[symbol][lane] (list of closed row dicts t,ct,o,h,l,c,v,qv,tb,tq), cutoff_ms; safe canonical core facade (core.rolling_range_percentile, core.wilder_atr, core.atr_pct, core.vwap, core.signed_efficiency, core.frozen_range_chronology, core.returns_at, core.range_at, core.episode_metrics, core.strict_swings_causal, core.lag_trained_residual_split, core.pearson_corr_beta, core.anchored_vwap, core.reference_distance, core.oi_changes, core.funding_summary; cutoff_ms auto-bound); spot_data[symbol][lane], metadata[symbol], positioning_data[symbol][kind:period], snapshots[kind][symbol] (normalized floats in ["values"]/["normalized"] and top-level keys, raw strings in ["raw"], plus market/units/timestamps/after_anchor/asset/cohort_member; absent stays absent, never 0), inputs[symbol]. Use core.* for canonical metric names; custom formulas allowed with distinct names/definitions. Builtins abs/all/any/bool/dict/enumerate/float/int/len/list/max/min/range/reversed/round/set/sorted/str/sum/tuple/zip/isinstance; direct log, exp, sqrt, mean, median, stdev, quantiles, variance. No imports, reflection, I/O. Assign result={symbol:{"status":"evaluated", ...}}.',schema(['code'],{'code':S,'symbols':STRINGS,'lanes':STRINGS,'markets':STRINGS,'positioning':{'type':'array','items':O},'snapshot_kinds':STRINGS,'basis_handles':STRINGS,'purpose':S})),
'acquire_more':('Optional owner-authorized native read-only closed history expansion within fixed symbol scope and cutoff; reuse sufficient retained histories. No historical replay acquisition.',schema(['lane','depth'],{'lane':S,'depth':I,'symbols':STRINGS})),
'positioning':('Retained OI/funding, global_account_ls, top_pos_ls, taker_ls histories and separate oi_live snapshot. Only OI/funding can fetch if enabled. Explicit period for histories except funding. Quantity and notional separate.',schema(['symbol','kind'],{'symbol':S,'kind':{'type':'string','enum':['oi','funding','global_account_ls','top_pos_ls','taker_ls','oi_live']},'period':S,'limit':I,'steps':O,'last_n':I,'fetch':B})),
'batch_positioning':('Population-wide retained positioning summaries and raw handles, one row per symbol; join with price results.',schema(['kind'],{'kind':S,'period':S,'symbols':STRINGS,'limit':I,'steps':O,'last_n':I})),
'snapshot_table':('Read retained ticker24h, premium_all, funding_info or spot_ticker24h by authorized scope; numeric fields, original raw data, timestamps, after_anchor, no implied funding default.',schema(['kind'],{'kind':S,'symbols':STRINGS})),
'retained_document':('Read exact indexed analysis/basis/external document or selected dot field. Retains source handle, not independent proof.',schema(['name'],{'name':S,'field':S})),
 'collector_market':('Read run-pinned 5m native executed-flow summaries for all authorized symbols; explicit aligned UTC half-open window, no network, supporting only. Inspect resulting table selectively.',schema(['start_ms','end_ms'],{'start_ms':I,'end_ms':I,'symbols':STRINGS})),
'collector_cards':('Read up to 16 symbols from the run-pinned collector cache using flow/profile/benchmark/focus/daily lane. Detail=true requires one symbol and retains exact ladder/CVD; no network; supporting only.',schema(['symbols','lane','start_ms','end_ms'],{'symbols':STRINGS,'lane':S,'start_ms':I,'end_ms':I,'detail':B})),
'collector_reconcile':('Diagnostic comparison of a pinned collector handle against aligned retained native klines (total base/quote and taker buy base); no G1 promotion or network.',schema(['handle','lane'],{'handle':S,'lane':S})),
'collector_detail':('Page exact retained collector ladder, CVD or lineage proof from one current-run detailed card. No network.',schema(['handle','field'],{'handle':S,'field':S,'offset':I,'limit':I})),
'basis_specialist':('Qualified read-only specialist query; compact summary, raw handle and pageable data. See basis_schema and BASIS_SPECIALIST_GUIDE.md.',schema(['name','arguments'],{'name':S,'arguments':O})),
'basis_schema':('Read retained qualified tool input schema on demand; provider catalogue checked on access.',schema(['name'],{'name':S})),
'basis_detail':('Page or select exact nested specialist evidence by handle and field name (direct advertised field like footprint, flowSegments, comparableBands, openInterestTrend, basisPercent, bins, windows, or explicit dot path like items.0.footprint or provenance.handles).',schema(['handle'],{'handle':S,'field':S,'offset':I,'limit':I})),
'basis_detail_batch':('G4: Multi-handle, multi-field detail lookup in one round-trip. requests=[{handle, fields:[...], offset?, limit?}].',schema(['requests'],{'requests':{'type':'array','items':O}})),
'basis_batch':('Acquire independent specialist observations in a provider-aware batch; no fixed candidate count.',schema(['requests'],{'requests':{'type':'array','items':O}})),
'basis_profile':('Construct a genuine trade-at-price profile/footprint over a closed minute-aligned half-open episode. Adaptive slicing and reconciliation; partial windows never produce a full profile. Explicit price bucket; no silent coarsening.',schema(['symbol','start_ms','end_ms','bucket_size'],{'symbol':S,'start_ms':I,'end_ms':I,'bucket_size':{'type':'number'},'market':S,'initial_minutes':I,'value_area_percent':I,'timeout_s':I})),
'prior_intelligence':('Bounded read-only access to the frozen prior intelligence_state and preflight attention report for this run.',schema([],{'section':{'type':'string','enum':['preflight','hypotheses','benchmark','external_clock','evidence_registry']},'symbol':S,'include_registry':B,'states':STRINGS})),
'register_evidence_handle':('Recovery path returning a SHA-256-bound evidence_registry entry (all handle-producing tools auto-stage automatically).',schema(['handle'],{'handle':S,'source_type':S})),
'save_profile_segment':('Manual recovery path retaining an orderflow_read window handle (normal orderflow_read auto-persists valid segments).',schema(['handle'],{'handle':S})),
'query_profile_segments':('Query retained profile segments across runs for the exact instrument lifecycle and half-open interval.',schema(['symbol','start_ms','end_ms'],{'symbol':S,'start_ms':I,'end_ms':I,'market':S,'venue':S})),
'compose_profile':('Deterministically compose retained profile segments and reconcile against matching native closed klines (G1 enforced).',schema(['symbol','start_ms','end_ms'],{'symbol':S,'start_ms':I,'end_ms':I,'market':S,'segment_ids':STRINGS,'target_bin_width':{'type':'number'},'value_area_percent':I})),
'render_chart':('Host-owned neutral closed-bar chart. Set enhanced=true for an exact JSON sidecar, optionally with a same-run detailed profile_card_handle; missing inputs remain explicit.',schema(['symbol','timeframe'],{'symbol':S,'timeframe':S,'bars':I,'vp_handle':S,'include_oi':B,'include_oi_notional':B,'mask_ticker':S,'enhanced':B,'profile_card_handle':S})),
'render_executed_flow':('Host-owned bounded single-window executed-flow (buy/sell + delta per price) ladder renderer from a run-local orderflow_read or detailed collector_cards handle, with explicit units, reconciliation/coverage/truncation badges, and unobserved-gap distinction. Multi-candle footprints are unsupported.',schema(['handle'],{'handle':S,'mask_ticker':S,'multi_candle':B})),
'prepare_visual_review':('Build a thesis-free neutral C1 packet JSON inside output_dir/visual/ from run-local chart handles for isolated visual-worker invocation.',schema(['chart_handles'],{'chart_handles':STRINGS,'mask_tickers':O})),
'record_visual_adjudication':('Record validated C2 disagreement adjudication bound to retained numerical handles.',schema(['topic','c1_observation','numerical_checks','verdict','handles'],{'topic':S,'c1_observation':S,'numerical_checks':A,'verdict':{'type':'string','enum':['confirmed','refuted_by_exact_math','preserved_as_unresolved_tension']},'handles':STRINGS,'notes':S})),
'basis_health':('Read-only Basis route health snapshot (quota remaining, cooldown, endpoint breaker state); never probes network or exposes secrets.',schema([],{})),
'native_l2_depth':('Fetch public Binance USD-M Futures L2 orderbook depth and compute qualified multi-tier slippage (operating size + $10k + $100k) with live_observed_ms provenance.',schema(['symbol'],{'symbol':S,'limit':I,'notionals_usd':{'type':'array','items':{'type':'number'}},'operating_size_usd':{'type':'number'}})),
'batch_candidate_bundle':('Batched multi-symbol candidate bundle: combines targeted positioning, per-symbol native L2 depth curves, and optional Collector V4 cards in one compact round-trip with handle pointers.',schema(['symbols'],{'symbols':STRINGS,'period':S,'positioning_limit':I,'fetch_positioning':B,'include_l2':B,'l2_limit':I,'notionals_usd':{'type':'array','items':{'type':'number'}},'operating_size_usd':{'type':'number'},'collector_lane':S,'collector_start_ms':I,'collector_end_ms':I,'collector_detail':B})),
'v4_primitives':('Run objective Collector V4 / native analytical primitives over retained handles or local V4 SQLite (zero network, no intent labels): flow_breadth, delta_displacement, poc_migration, lvn_zones, developing_structure, flow_oi_co_movement, footprint_imbalance, extreme_price_aggression, composite_auction, flow_persistence, benchmark_1m, daily_continuity, collector_discovery_scan. daily_continuity and developing_structure require symbol; delta_displacement requires handle, first_open, last_close; flow_oi_co_movement requires symbol, oi_handle and one to 16 distinct flow handles (handles list or a single handle); flow_persistence accepts distinct handles with symbol or configured local V4 and symbol. For exact ladder reducers, pass a detailed profile card handle and its symbol.',schema(['op'],{'op':{'type':'string','enum':['flow_breadth','delta_displacement','poc_migration','lvn_zones','developing_structure','flow_oi_co_movement','footprint_imbalance','extreme_price_aggression','composite_auction','flow_persistence','benchmark_1m','daily_continuity','collector_discovery_scan']},'handle':S,'handles':STRINGS,'symbol':S,'lane':S,'cohorts':O,'low_volume_fraction':{'type':'number'},'recent_bars':I,'oi_handle':S,'bucket_ms':I,'first_open':{'type':'number'},'last_close':{'type':'number'},'imbalance_ratio':{'type':'number'},'extreme_band_pct':{'type':'number'},'start_ms':I,'end_ms':I,'days':I,'top_k':I,'min_quote_usd':{'type':'number'}})),
'normalized_positioning_snapshot':('Normalize retained premium_all and funding_info snapshots; preserves rateType and keeps omitted fundingInfo cadence strictly null/unverified.',schema([],{'symbols':STRINGS})),
'broad_positioning_survey':('Cost-controlled broad native positioning survey across authorized universe using cheap snapshots without claiming full-universe OI recall.',schema([],{'symbols':STRINGS})),
'targeted_positioning':('Combine normalized native premium/funding_info snapshot with targeted openInterestHist and settled fundingRate retrieval for investigated symbols.',schema(['symbols'],{'symbols':STRINGS,'period':S,'limit':I,'fetch':B})),
'candidate_correlation_matrix':('Aligned same-horizon pairwise return correlation matrix among investigated symbols; informative diagnostic only.',schema(['symbols'],{'symbols':STRINGS,'lane':S,'lookback':I,'min_overlap':I})),
'batch_measure_multi_lane':('Bounded parallel_safe host batching across multiple lanes returning deterministic lane-keyed handles.',schema(['lanes','measurements'],{'lanes':STRINGS,'measurements':{'type':'array','items':{'type':'object','required':['op'],'properties':{'op':S,'as':S,'args':O},'additionalProperties':False}},'symbols':STRINGS,'workers':I})),
'query_market_structure':('Read-only typed query across snapshot-bound causal structural evidence (swings, HH/HL/LH/LL, closed breaks, 3-bar FVGs, range/session excursions & reclaims, displacement) with strict 3-valued Match/Non-match/Unknown denominators, ordered event sequences, cross-lane joins, and optional on-demand derived views (eqh_eql, ifvg, ob_origin, breaker, dealing_range). Returns real 32-hex ResultStore handle.',schema([],{'lanes':STRINGS,'symbols':STRINGS,'filters':A,'sequence':O,'return_fields':STRINGS,'sort':A,'offset':I,'limit':I,'on_demand':O})),
'comparative_triage':('Read-only comparative triage and witness view over investigated candidates at this run cutoff: lifecycle stage, timeframe alignment/conflicts, tie groups, contradictory evidence, remaining room, and selected-vs-rejected witnesses. No universal score, direction quota, shortlist cap or liquidity cutoff is applied; it informs research allocation only.',schema(['candidates'],{'candidates':{'type':'array','items':O},'selected_symbols':STRINGS,'close_alternative_symbols':STRINGS})),
'preliminary_economics':('Read-only preliminary economic range for research-effort allocation: risk-sized proposed_notional_usd is kept separate from $10k/$50k/$100k reference tiers, unknown stays unknown (never 0), no slippage extrapolation beyond observed depth. Never authorizes execution.',schema(['symbol','proposed_notional_usd'],{'symbol':S,'proposed_notional_usd':{'type':'number'},'direction':S,'entry_low':{'type':'number'},'entry_high':{'type':'number'},'invalidation':{'type':'number'},'target_price':{'type':'number'},'slippage_summary':O,'fee_rt_bps':{'type':'number'},'funding_carry_bps':{'type':'number'},'spread_bps':{'type':'number'},'slippage_includes_spread':B,'lifecycle_stage':S})),
'candidate_dossier':('Build compact native-Python candidate dossier (anchored daily/weekly VWAP, bar-approximated VP, candle taker-delta proxy) for one authorized symbol.',{'type':'object','additionalProperties':False,'required':['symbol'],'properties':{'symbol':{'type':'string'},'lane':{'type':'string','enum':['15m','1h','4h','1d']},'vp_bins':{'type':'integer','minimum':4,'maximum':200},'delta_window':{'type':'integer','minimum':1,'maximum':240},'supporting_handles':{'type':'array','items':{'type':'string'}},'outstanding_questions':{'type':'array','items':{'type':'string'}}}}),
'render_report':('Write C03_RESEARCH.md and the evidence receipt. Completed independent_discovery requires status=completed, method_or_query, material_findings and current evidence_handles. Bind shortlisted_symbols to comparative_decisions and supply no_investigation_reason when empty. Document a real evidence exception with status=exception and exception_reason. Use {{table:key}} with exact handle columns when useful.',schema(['markdown'],{'markdown':S,'tables':O,'evidence_handles':STRINGS,'specialist_review':{'type':'array','items':O},'independent_discovery':O})),
}

TOOLS['v4_primitives'][1].update({
    'if': {'properties': {'op': {'const': 'flow_breadth'}}, 'required': ['op']},
    'then': {'required': ['handle']},
})


class ValidationError(ValueError):
    """Schema/argument validation error raised before executing tool logic."""


def advertised_tools(*, novel_python_enabled=False):
    hidden = RETIRED_TOOLS | HIDDEN_COMPAT_TOOLS
    if not novel_python_enabled:
        hidden |= {'run_local_python'}
    return [
        {'name': name, 'description': description, 'inputSchema': spec, 'input_schema': spec}
        for name, (description, spec) in TOOLS.items() if name not in hidden
    ]


def _coerce_finite_number(val, field, hint):
    """Coerce unambiguous int/float/plain-numeric strings to float; reject bools/NaN/Inf."""
    if type(val) is bool:
        raise ValidationError(f'invalid numeric item in {field}: got bool {val!r} (expected finite number).{hint}')
    if isinstance(val, (int, float)):
        out = float(val)
    elif isinstance(val, str):
        cleaned = val.strip().replace(',', '')
        if not re.fullmatch(r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?', cleaned):
            raise ValidationError(f'invalid numeric item in {field}: got string {val!r} (expected plain finite number like 10000).{hint}')
        out = float(cleaned)
    else:
        raise ValidationError(f'invalid numeric item in {field}: got {type(val).__name__} {val!r} (expected finite number).{hint}')
    if not math.isfinite(out):
        raise ValidationError(f'invalid numeric item in {field}: must be finite.{hint}')
    return out


def coerce_args(tool_name, args):
    """Cleanly coerce unambiguous CLI/PowerShell numeric encodings without hiding bad inputs."""
    if not isinstance(args, dict):
        return args
    hint = f" Example: {TOOL_EXAMPLES[tool_name]}" if tool_name in TOOL_EXAMPLES else ''
    out = dict(args)
    if tool_name in ('native_l2_depth', 'batch_candidate_bundle'):
        if 'notionals_usd' in out and out['notionals_usd'] is not None:
            raw = out['notionals_usd']
            if isinstance(raw, str):
                try:
                    raw = json.loads(raw)
                except ValueError as exc:
                    raise ValidationError(f'invalid argument type: notionals_usd got unparseable string (expected JSON array of numbers).{hint}') from exc
            if not isinstance(raw, list):
                raise ValidationError(f'invalid argument type: notionals_usd got {type(raw).__name__} (expected array of numbers).{hint}')
            out['notionals_usd'] = [_coerce_finite_number(x, 'notionals_usd', hint) for x in raw]
        if 'operating_size_usd' in out and isinstance(out['operating_size_usd'], str):
            out['operating_size_usd'] = _coerce_finite_number(out['operating_size_usd'], 'operating_size_usd', hint)
    return out


def validate_args(spec,args,tool_name=None):
    hint=f" Example: {TOOL_EXAMPLES[tool_name]}" if tool_name in TOOL_EXAMPLES else ''
    if not isinstance(args,dict):raise ValidationError('tool arguments must be an object'+hint)
    missing=sorted(set(spec['required'])-set(args))
    if tool_name == 'v4_primitives' and args.get('op') == 'flow_breadth' and not args.get('handle'):
        missing.append('handle')
    extra=sorted(set(args)-set(spec['properties']))
    if missing or extra:
        parts=[]
        if missing:parts.append('missing='+str(missing))
        if extra:parts.append('unexpected='+str(extra))
        raise ValidationError(f"invalid tool argument names ({'; '.join(parts)}); valid={sorted(spec['properties'])}.{hint}")
    types={'string':str,'integer':int,'boolean':bool,'object':dict,'array':list,'number':(int,float)}
    for k,v in args.items():
        s=spec['properties'][k]
        if 'anyOf' in s:
            if not any((type(v) in types[sub['type']] if isinstance(types[sub['type']],tuple) else type(v) is types[sub['type']]) for sub in s['anyOf']):
                raise ValidationError(f"invalid argument type: {k} got {type(v).__name__} (expected {[sub['type'] for sub in s['anyOf']]}).{hint}")
            continue
        typ=types[s['type']]
        if (type(v) not in typ if isinstance(typ,tuple) else type(v) is not typ):raise ValidationError(f'invalid argument type: {k} got {type(v).__name__} (expected {s["type"]}).{hint}')
        if 'enum' in s and v not in s['enum']:raise ValidationError(f"invalid enum: {k}={v!r}; expected {s['enum']}.{hint}")
        if typ is list and s.get('items',{}).get('type') in types:
            item_t=types[s['items']['type']]
            bad=[(idx,type(i).__name__) for idx,i in enumerate(v) if (type(i) not in item_t if isinstance(item_t,tuple) else type(i) is not item_t)]
            if bad:raise ValidationError(f"invalid array items in {k} (expected {s['items']['type']}; bad={bad[:4]}).{hint}")


RECOVERABLE_EXC=(ValueError,RuntimeError,KeyError,LookupError,OSError,TimeoutError)


def _mirror_mcp_trace_and_span(research, name, args, *, started_ms, elapsed_ms, is_err, err_cat, err_msg, output_bytes):
    """Best-effort mirror of MCP tool calls into c03_tool_trace.jsonl & c03_task_spans.jsonl (WP5.1/WP5.4)."""
    out_dir = getattr(research, 'out', None)
    if out_dir is None and isinstance(getattr(research, 'cfg', None), dict) and research.cfg.get('output_dir'):
        out_dir = Path(research.cfg['output_dir'])
    if out_dir is None:
        return
    try:
        out_p = Path(out_dir).resolve()
        out_p.mkdir(parents=True, exist_ok=True)
        ended_ms = int(time.time() * 1000)
        import c03_tool as _c3t
        import diagnostic_spans as _ds
        stage = _c3t.classify_c03_stage(name)
        trace_path = out_p / 'c03_tool_trace.jsonl'
        _ds.append_jsonl_locked(trace_path, {
            'ts_ms': ended_ms,
            'tool': name,
            'stage': stage,
            'via': 'mcp',
            'args': args,
            'is_error': bool(is_err),
            'error_category': err_cat,
            'error_msg': err_msg,
            'elapsed_ms': round(float(elapsed_ms), 2),
            'output_bytes': int(output_bytes),
            'cache_hit': False,
            'is_duplicate_query': False,
        })
        _ds.SpanRecorder(out_p / 'c03_task_spans.jsonl', run_id=getattr(research, 'run_id', None), component='c03_mcp').record(
            name, started_ms=started_ms, ended_ms=ended_ms, elapsed_ms=elapsed_ms, stage=stage,
            outcome=('error' if is_err else 'ok'), error=err_msg, meta={'via': 'mcp', 'output_bytes': int(output_bytes)},
        )
    except Exception:
        pass


def dispatch(research,msg,*,from_cli=False):
    method=msg.get('method');params=msg.get('params') or {}
    if method=='initialize':
        requested=params.get('protocolVersion');version=requested if requested in ('2024-11-05','2025-03-26','2025-06-18') else '2025-03-26'
        return {'protocolVersion':version,'capabilities':{'tools':{}},'serverInfo':{'name':'openbot-c03','version':'1.4.0-rc7-dev14-c2.2-g2-r1'}}
    if method=='ping':return {}
    if method=='tools/list':return {'tools':advertised_tools(novel_python_enabled=getattr(getattr(research, 'runner', None), 'available', False))}
    if method=='tools/call':
        name=params.get('name');args=params.get('arguments',{})
        if name in RETIRED_TOOLS:return {'isError':True,'errorCategory':'validation','content':[{'type':'text','text':f'tool retired: {name} (Basis is permanently excluded from active dependencies)'}]}
        if name not in TOOLS:
            hint = ' Use snapshot_table for retained market snapshots.' if name == 'snapshot' else ' See tools/list for supported names.'
            return {'isError':True,'errorCategory':'validation','content':[{'type':'text','text':'unknown tool.' + hint}]}
        t_start_ms = int(time.time() * 1000)
        t0 = time.monotonic()
        try:
            args=coerce_args(name,args)
            validate_args(TOOLS[name][1],args,tool_name=name)
        except ValidationError as exc:
            err_txt = sanitize_error_message(f'ValidationError: {exc}',max_len=1000)
            if not from_cli:
                _mirror_mcp_trace_and_span(research, name, args if isinstance(args, dict) else {}, started_ms=t_start_ms, elapsed_ms=(time.monotonic()-t0)*1000.0, is_err=True, err_cat='validation', err_msg=err_txt[:200], output_bytes=len(err_txt.encode('utf-8')))
            return {'isError':True,'errorCategory':'validation','content':[{'type':'text','text':err_txt}]}
        try:
            research.refresh_overlay()
            result=getattr(research,name)(**args)
            text=json.dumps(result,ensure_ascii=False,allow_nan=False,separators=(',',':'))
            if len(text.encode())>2*1024*1024:raise ValueError('response too large; use narrower scope or paginated result inspection')
            if not from_cli:
                _mirror_mcp_trace_and_span(research, name, args, started_ms=t_start_ms, elapsed_ms=(time.monotonic()-t0)*1000.0, is_err=False, err_cat=None, err_msg=None, output_bytes=len(text.encode('utf-8')))
            return {'content':[{'type':'text','text':text}]}
        except RECOVERABLE_EXC as exc:
            err_txt = sanitize_error_message(f'{type(exc).__name__}: {exc}',max_len=1000)
            if not from_cli:
                _mirror_mcp_trace_and_span(research, name, args, started_ms=t_start_ms, elapsed_ms=(time.monotonic()-t0)*1000.0, is_err=True, err_cat='recoverable_tool_error', err_msg=err_txt[:200], output_bytes=len(err_txt.encode('utf-8')))
            return {'isError':True,'errorCategory':'recoverable_tool_error','content':[{'type':'text','text':err_txt}]}
        except Exception as exc:
            err_txt = sanitize_error_message(f'{type(exc).__name__}: {exc}',max_len=1000)
            if not from_cli:
                _mirror_mcp_trace_and_span(research, name, args, started_ms=t_start_ms, elapsed_ms=(time.monotonic()-t0)*1000.0, is_err=True, err_cat='uncaught_runtime_failure', err_msg=err_txt[:200], output_bytes=len(err_txt.encode('utf-8')))
            return {'isError':True,'errorCategory':'uncaught_runtime_failure','content':[{'type':'text','text':err_txt}]}
    raise ValueError('method not supported')


def serve(research):
    for line in sys.stdin:
        ident=None
        try:
            if len(line.encode())>2*1024*1024:raise ValueError('request size limit')
            msg=json.loads(line);ident=msg.get('id')
            if 'id' not in msg:continue # initialized notifications etc.
            response={'jsonrpc':'2.0','id':ident,'result':dispatch(research,msg)}
        except Exception as exc:response={'jsonrpc':'2.0','id':ident,'error':{'code':-32602,'message':str(exc)[:500]}}
        print(json.dumps(response,ensure_ascii=False,allow_nan=False),flush=True)

if __name__=='__main__':
    ap=argparse.ArgumentParser();ap.add_argument('--config',required=True);args=ap.parse_args()
    r=Research(json.loads(Path(args.config).read_text(encoding='utf-8-sig')))
    try:serve(r)
    finally:r.close()
