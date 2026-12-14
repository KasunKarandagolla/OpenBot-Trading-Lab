"""Session 6A code/source/coverage flags, independent of legacy live gates."""
from .contracts import ContractError, utc
from .pack_contracts import contracts, scenario_budget

OFFLINE='IMPLEMENTED_AND_INDEPENDENTLY_ORACLE_TESTED_OFFLINE'
SOURCE='SOURCE_CAPABILITY_REQUIRED'
PENDING='DEFINITION_PENDING'
COMPONENT_VERIFICATION = {
    'M12': 'SUPPLIED_REFERENCE_OR_SELECTED_PARENT_HISTORY_AND_SAME_INTERVAL_TRIAL',
    'M13': 'EXPERIMENTAL_UTC_SESSION_VARIANT_ONLY',
    'M14': 'DECLARED_TIME_WINDOW_AND_TIMEZONE_COMPONENT_ONLY',
    'M15': 'NONE_DEFINITION_PENDING',
}
METHOD_PATHS={
    'M01':'numerics.confirmed_swings/swing_ladder','M02':'method_engine.evaluate_methods/swing_breaks',
    'M03':'method_engine.evaluate_methods/order_blocks','M04':'structures.equal_level_references',
    'M05':'family_engine.boundary_family','M06':'method_engine.order_blocks',
    'M07':'method_engine.zone_lifecycle','M08':'structures.gap_lifecycle',
    'M09':'structures.gap_lifecycle','M10':'method_engine.zone_lifecycle','M11':'method_engine.ote',
    'M12':'method_engine.crt','M13':'method_engine.amd','M14':'method_engine.timed_subclass',
    'M15':None,'M16':'method_engine.auction','M17':'specialists.true_profile',
    'M18':'specialists.profile_nodes/first_profile_revisit','M19':'numerics.anchored_value',
    'M20':'measurements.value_extension/family_engine.value_reversion',
    'M21':'measurements.flow_divergence/specialists.trade_delta','M22':'specialists.footprint',
    'M23':'specialists.aggression_attempts','M24':'specialists.aggression_attempts',
    'M25':'method_engine.depth_walls/depth_sequence','M26':'measurements.oi_decomposition',
    'M27':'measurements.funding_basis','M28':'specialists.liquidations',
    'M29':'measurements.persistent_residual/sector_strength',
    'M30':'numerics.compression/context.build_context','M31':'measurements.catalyst'}
FAMILY_PATHS={'F1':'continuation','F2':'boundary_family','F3':'compression_family',
    'F4':'boundary_family','F5':'boundary_family','F6':'boundary_family/balance_references',
    'F7':'value_reversion','F8':'relative_family','F9':'shock_family'}


def manifest(config):
    from .method_engine import DEPENDENCIES
    from .shadow_methods import SHADOW_METHODS
    methods=[]
    for m in config['methods']:
        mid=m['id'];pending=mid in {'M14','M15'};dependent=mid in DEPENDENCIES and not pending
        methods.append({'id':mid,'name':m['name'],'code_path':METHOD_PATHS[mid],
            'status':PENDING if pending else SOURCE if dependent else OFFLINE,
            'implemented_code':mid!='M15','source_supported':False,
            'algorithm_oracle_tested':not pending,
            'component_verification_scope':COMPONENT_VERIFICATION.get(mid, 'BOUNDED_OFFLINE_COMPONENTS'),
            'method_formation_verified':False,
            'whole_universe_coverage':False,'empirically_useful':False,
            'production_enabled':False,'required_source':DEPENDENCIES.get(mid,'CLOSED_SOURCE_ALIGNED_SELECTED_OHLCQV'),
            'test_oracle':'tests/test_session6a.py + inherited authentic regression suites',
            'live_qualification':'SESSION_3_LOCAL_REQUIRED; NOT_ESTABLISHED_BY_CLOUD_FIXTURES'})
    return {'version':'analytical-capabilities-6a.1','methods':methods,
        'shadow_methods':[dict(m,whole_universe_coverage=False,empirically_useful=False,
            qualification='TRIAL_ONLY; SOURCE_AND_OWNER_ADMISSION_REQUIRED') for m in SHADOW_METHODS],
        'families':[{'id':f,'code_path':'researcher.family_engine.'+p,'status':OFFLINE,
            'implemented_code':True,'source_supported':False,'method_formation_verified':False,
            'whole_universe_coverage':False,'empirically_useful':False,'production_enabled':False}
            for f,p in FAMILY_PATHS.items()],
        'remote_packs':contracts(),'budget_scenario':scenario_budget(),
        'qualification_policy':'OFFLINE_ALGORITHMS_DO_NOT_PROMOTE_LIVE_SOURCE_GATES'}


def analyze_selected(bars,tick,*,cutoff,as_of,benchmark=None,references=(),inputs=None,
                     current_episodes=False,selection=None):
    from .family_engine import closed_prefix, continuation, evaluate_families
    from .method_engine import evaluate_methods, swing_ladder_method
    from .research import fact_id

    bars=closed_prefix(bars,cutoff=cutoff,as_of=as_of)
    inputs=inputs or {}
    scope=tuple((b.id,b.available_at or b.received_at) for b in bars)
    m01_inputs=fact_id(tick,scope)
    if selection=='M01':
        # Retain the protected ladder reference for later boundary questions.
        # This reference was previously discovered while emitting the entire
        # F1 graph. The named question needs only the geometry as shared context.
        ladder_reference = continuation(bars,tick,latest=current_episodes) if bars else None
        reference_candidates = ([ladder_reference] if ladder_reference and ladder_reference['timeline'] else [])
        return {'evaluation_inputs_sha256':m01_inputs, 'm01_inputs_sha256':m01_inputs,
                'families':[], 'methods':[swing_ladder_method(bars,tick,as_of=as_of)], 'shadow_methods':[],
                'reference_candidates':reference_candidates}

    from .shadow_methods import crt_tbs_shadow, supplied_crt_tbs_shadow, wyckoff_shadow
    references=tuple(r for r in references if utc(r.known_at)<=utc(cutoff) and utc(r.available_at)<=utc(as_of))
    bench=closed_prefix(benchmark,cutoff=cutoff,as_of=as_of) if benchmark is not None else ()
    bench_scope=tuple((b.id,b.available_at or b.received_at) for b in bench)
    family_source={f:inputs[k] for f,k in (('F6','true_profiles'),('F7','event_anchor'),
                                          ('F9','observed_liquidation')) if k in inputs}
    family_inputs={f:fact_id(tick,scope,current_episodes,
        references if f in ('F2','F3','F4','F5','F7','F8') else (),
        bench_scope if f in ('F8','F9') else (),
        family_source.get(f))
        for f in FAMILY_PATHS if selection not in FAMILY_PATHS or selection==f}
    family_selection=selection if selection in FAMILY_PATHS else 'F6' if selection=='M32' else None
    families=[] if selection=='M33' else evaluate_families(
        bars,tick,cutoff=cutoff,as_of=as_of,benchmark=bench or None,references=references,
        profiles=inputs.get('true_profiles',()),event_anchor=inputs.get('event_anchor'),
        liquidation=inputs.get('observed_liquidation'),current_episodes=current_episodes,selection=family_selection)
    methods=[]
    if selection is None or selection in METHOD_PATHS:
        methods=evaluate_methods(bars,tick,cutoff=cutoff,as_of=as_of,benchmark=bench or None,
                                 references=references,families=families,inputs=inputs)
        if selection:
            methods=[m for m in methods if m['method_id']==selection]
    from .structures import Reference
    shadow=[]
    if selection in (None,'M32'):
        balance=tuple(Reference(**h['reference']) for h in families if current_episodes
            and h['family']=='F6' and h.get('reference') and h['details'].get('balance_established')
            and h['reference']['kind'] in {'RANGE_BOTTOM','RANGE_TOP'})
        shadow.append(wyckoff_shadow(bars,tick,cutoff=cutoff,as_of=as_of,measured_balance=balance))
    if selection in (None,'M33'):
        if 'M33' in inputs:
            shadow.append(supplied_crt_tbs_shadow(inputs['M33'],cutoff=cutoff,as_of=as_of,tick=tick))
        else:
            shadow.append(crt_tbs_shadow(None,(),selection_known_at=cutoff,cutoff=cutoff,as_of=as_of,
                tick=tick,atr_ref=1,source_complete=False))
    fingerprint=fact_id(tick,scope,bench_scope,current_episodes,references,inputs)
    bundle={'evaluation_inputs_sha256':fingerprint,'m01_inputs_sha256':m01_inputs,
        'family_inputs_sha256':family_inputs,'families':families if selection is None or selection in FAMILY_PATHS else [],
        'methods':methods,'shadow_methods':shadow}
    if selection is not None:
        return bundle
    from .measurement_coverage import selected
    return {**bundle,'measurements':selected(bars,tick,methods,references,bench or None),
        'execution_scope':'BOUNDED_SELECTED_ORACLE_RECONSTRUCTION',
        'mode':'OFFLINE_OR_SOURCE_RECONSTRUCTION; NOT_PROSPECTIVE_LIVE_QUALIFICATION',
        'episode_selection':'LATEST_CAUSALLY_CONFIRMED_REFERENCE' if current_episodes else 'FIRST_RETAINED_EPISODE',
        'production_enabled':False,'new_orders_created':0,'remote_requests':0}


def qualified_route_a(bundle,capability,*,native_symbol,timeframe,cutoff):
    """Exact source-qualified adapter. Offline results cannot nominate via A."""
    from .family_engine import COMPRESSION_VERSION, VERSION
    if not capability or capability.get('production_enabled') is not True:return []
    if (capability.get('qualification')!='QUALIFIED' or capability.get('venue')!='BINANCE_USDM'
            or native_symbol not in capability.get('exact_contracts',())
            or timeframe not in capability.get('timeframes',()) or cutoff!=capability.get('cutoff')
            or capability.get('formula_version') not in (VERSION, COMPRESSION_VERSION)
            or not capability.get('source_oracle_receipt_hash')):
        raise ContractError('UNQUALIFIED_ANALYTICAL_ROUTE_A')
    return [{'route':'REMOTE_STRUCTURE','family':h['family'],'reference_id':h['reference_id'],
        'native_symbol':native_symbol,'stage':h['stage'],'evidence_ids':[e['id'] for e in h['timeline']],
        'source_oracle_receipt_hash':capability['source_oracle_receipt_hash']}
        for h in bundle['families'] if h['family'] in capability.get('families',()) and h['formula_version']==capability['formula_version']
        and h['stage'] in {'EARLY','DEVELOPING','APPROACHING_DECISION','CONFIRMED'} and h['reference_id']]
