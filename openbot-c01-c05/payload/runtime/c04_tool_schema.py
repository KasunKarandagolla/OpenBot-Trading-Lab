"""Exact top-level argument contracts, shared by CLI discovery and dispatch.
Nested analytical objects are described in C04_DRAFT_CONTRACT.md.
"""
from copy import deepcopy
S={'type':'string'}; N={'type':'number'}; I={'type':'integer'}; O={'type':'object'}; A={'type':'array'}; B={'type':'boolean'}; NN={'type':['number','null']}
def spec(required=None, optional=None):
    props={k:deepcopy(v) for k,v in {**(required or {}),**(optional or {})}.items()}
    return {'type':'object','properties':props,'required':list(required or {}),'additionalProperties':False}
H={'handle_id':S}; P={'symbol':S,'fields':{'type':'array','items':S},'full':B}
WINDOW={'symbol':S,'lane':{'type':'string','enum':['15m','1h','4h','1d']},'bars':I}
G={'direction':{'enum':['long','short']},'entry_low':N,'entry_high':N,'invalidation':N}
SCHEMAS={
 'capabilities':spec(),'context':spec({},{'compact':B,'full':B,'fields':{'type':'array','items':S}}),'candidate':spec({'opportunity_id':S}), 'report':spec({'name':S}),
 'evidence_status':spec(H),'artifact':spec(H,P),'artifact_unqualified':spec(H,P),
 'geometry':spec({**G,'references':{'type':'array','items':{'type':'object','required':['id','level'],'properties':{'id':S,'level':N},'additionalProperties':True}}}), 'carry':spec({'direction':G['direction'],'rate_pct':N,'cadence_hours':N,'settlements':I}),
 'settlements':spec({'horizon_ms':I,'cadence_hours':N}),
 'friction':spec({'direction':G['direction'],'slippage':O},{'fee_rt_bps':NN,'carry_cost_pct':NN,'extra_spread_bps':NN,'slippage_includes_spread':{'type':['boolean','null']}}),
 'adjusted':spec({**G,'destination':N,'favorable_cost_pct':NN,'adverse_cost_pct':NN}),
 'evaluate_scenarios_batch':spec({'scenarios':{'type':'array','items':O,'minItems':1,'maxItems':64}}),
 'bps_to_pct':spec({'bps':N}),'pct_to_bps':spec({'pct':N}), 'count_claim':spec({'claim':O,'measurement':O}),
 'watermark':spec({'symbol':S,'boundary_symbol':S,'boundary_level':N,'boundary_lane':S,'boundary_observed_ms':I,'local_price':N,'local_lane':S,'local_close_ms':I,'decision_ms':I}),
 'frozen_measures':spec(WINDOW),'frozen_microstructure':spec({'symbol':S,'lane':WINDOW['lane']},{'bars':I}),'frozen_bars':spec(WINDOW),'frozen_structure':spec({'symbol':S},{'lane':WINDOW['lane'],'on_demand':O}),'frozen_chart':spec(WINDOW,{'include_oi':B,'include_approx_overlays':B,'enhanced':B,'profile_handle':S,'flow_handle':S}),
 'handoff_freshness':spec({},{'lane':S,'advisory_budget_ms':I}),
 'frozen_measures_batch':spec({'requests':{'type':'array','items':spec(WINDOW),'minItems':1,'maxItems':32}}),
 'build_c1_packet':spec({'chart_records':A},{'mask_tickers':{'type':['object','null'],'additionalProperties':S},'extra_neutral_legend':{'type':['array','null'],'items':S}}),
 'record_c2_adjudication':spec({'topic':S,'c1_observation':S,'numerical_checks':A,'verdict':S,'handles':A},{'notes':{'type':['string','null']}}),
 'validate_draft':spec({'draft':O},{'full_receipt':B}),
 'live_price_and_bars':spec({'symbol':S},{'lane':WINDOW['lane'],'limit':I,'as_of_ms':I,'include_ticker':B}),
 'live_positioning':spec({'symbol':S},{'kind':{'type':'string','enum':['oi','oi_live','funding','global_account_ls','top_pos_ls','taker_ls']},'period':S,'limit':I,'as_of_ms':I,'start_ms':I,'include_snapshot':B}),
 'live_l2_depth':spec({'symbol':S},{'limit':I,'notionals_usd':{'type':'array','items':N},'operating_size_usd':N}),
 'live_v4_cards':spec({'symbols':{'type':'array','items':S},'start_ms':I,'end_ms':I},{'lane':{'type':'string','enum':['profile','flow','benchmark','daily']},'detail':B,'as_of_ms':I}),
 'live_v4_primitives':spec({'op':{'type':'string','enum':['window_facts','flow_breadth','delta_displacement','poc_migration','lvn_zones','developing_structure','flow_oi_co_movement','footprint_imbalance','extreme_price_aggression','flow_persistence']}},{'handle_id':S,'handles':{'type':'array','items':S},'symbol':S,'lane':WINDOW['lane'],'cohorts':O,'low_volume_fraction':N,'recent_bars':I,'oi_handle':S,'bucket_ms':I,'first_open':N,'last_close':N,'imbalance_ratio':N,'extreme_band_pct':N,'persist':B}),
}

def normalize(method,args):
    a=dict(args)
    if method in ('artifact','artifact_unqualified','evidence_status'):
        if 'handle' in a:
            if 'handle_id' in a and a['handle_id']!=a['handle']:raise ValueError('conflicting handle and handle_id')
            a['handle_id']=a.pop('handle')
    return a


def validate_artifact_view(args):
    if args.get('full') is True and any(k in args for k in ('symbol', 'fields')):
        raise ValueError('full cannot be combined with projection; omit full for symbol/fields or omit symbol/fields for the complete artifact')


def schema_for(method):
    out=deepcopy(SCHEMAS[method])
    for k,v in out['properties'].items():
        if k.endswith('_pct') or k=='pct':out['properties'][k]={**v,'description':'Percentage points: 0.12 means 0.12%, equivalent to 12 bps.'}
        elif k.endswith('_bps') or k=='bps':out['properties'][k]={**v,'description':'Basis points: 12 means 0.12%.'}
    if method == 'validate_draft':
        out['properties']['draft']['description'] = (
            'C04_DRAFT_CONTRACT.md defines scenario conditions.readiness evidence trees '
            'and c05_obligation_bindings. Declare required observations with exact capability, '
            'metric scope, unit and comparator before requesting preparation.'
        )
    if method in ('artifact','artifact_unqualified','evidence_status'):
        out['properties']['handle_id']={**out['properties']['handle_id'],'description':'Original 32-hex evidence handle. Legacy handle accepted as alias; do not supply conflicting values.'}
    if method in ('artifact','artifact_unqualified'):
        out['properties']['fields']={**out['properties']['fields'],'description':'Exact original paths, or paths relative to each matching symbol object. Original array indices retained.'}
        out['properties']['full']={**out['properties']['full'],'description':'Opt in to the complete source. With full=true, omit symbol and fields.'}
        out.update({
            'if': {'properties': {'full': {'const': True}}, 'required': ['full']},
            'then': {'not': {'anyOf': [{'required': ['symbol']}, {'required': ['fields']}]}},
        })
    return out
