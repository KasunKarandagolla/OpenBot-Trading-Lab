"""Provisional C04 dossier contract and offline draft validation.
No C05 execution, state mutation, or claim of analytical acceptance. Numeric
geometry is recomputed from researcher-selected references. Evidence bindings
are checked against trusted host artifacts when available; offline evidence gaps
are explicit blockers, not schema errors or manufactured evidence.
"""
import copy
import math
import re
from c04_context import HANDLE, permitted_evidence_scope
from c04_scenario_state import contract_blockers, leaves
from c04_conditions import validate_condition, validate_entry_sequence, validate_obligation_bindings, ms, text, LANES
from c04_economics import (
    geometry, number, reference_friction, carry_sensitivity,
    settlements_for_horizon, adjusted_geometry, slippage_only_adjusted_geometry,
    evaluate_multipath_scenario,
)
import intelligence_state as ist

SCHEMA='openbot-c04-handover-v1-draft'
ATTENTION={'high','conditional','low','declined'}
PREPARATION={'suitable_now','suitable_conditional','not_suitable','unresolved'}
BOOK_LANES=('swing','tactical')
BOOK_STATUSES={'populated','empty','unassessed'}
EMPTY_BOOK_REASONS={
    'no_structural_edge',
    'regime_hostile',
    'benchmark_blocked',
    'data_or_coverage_gap',
    'correlated_exposure_only',
    'awaiting_confirmation',
}
READINESS={'ready','conditional','unresolved','invalidated','expired'}
DISPOSITION={'developed','retained','unattractive','invalidated','superseded','expired','unresolved'}
FORBIDDEN={'limit_price','stop_loss_order','take_profit_order','leverage','position_size_usd','order_quantity','order_id','execution_authorized','execute_trade','expected_profit','win_probability','expectancy','expectancy_claimed','calibrated_probability'}
ID=re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}$')


def identifier(v,n):
    if not isinstance(v,str) or not ID.fullmatch(v): raise ValueError(f'{n}: invalid identifier')
    return v


def _walk(o):
    if isinstance(o,dict):
        for k,v in o.items():
            if k in FORBIDDEN: raise ValueError(f'prohibited or unsupported field: {k}')
            _walk(v)
    elif isinstance(o,list):
        for v in o: _walk(v)
    elif isinstance(o,float) and not math.isfinite(o): raise ValueError('nonfinite value')


def _text_list(x,n,allow_empty=False):
    if not isinstance(x,list) or (not allow_empty and not x): raise ValueError(f'{n}: list required')
    for v in x: text(v,n)


def _handle_list(x,n,allow_empty=False):
    if not isinstance(x,list) or (not allow_empty and not x) or any(not isinstance(v,str) or not HANDLE.fullmatch(v) for v in x) or len(x)!=len(set(x)):
        raise ValueError(f'{n}: unique 32-hex handles required')
    return set(x)


def _walk_bound_field(artifact, field):
    cur = artifact
    trail = [artifact] if isinstance(artifact, dict) else []
    parts = field.split('.')
    for part in parts:
        if isinstance(cur, list):
            if not part.isascii() or not part.isdecimal():raise ValueError('invalid array index')
            cur = cur[int(part)]
        elif isinstance(cur, dict):
            cur = cur[part]
        else:
            raise KeyError(part)
        if isinstance(cur, dict):
            trail.append(cur)
    return cur, trail, parts


def _extract_symbol_and_lane(artifact, trail, parts):
    prov = artifact.get('provenance') if isinstance(artifact.get('provenance'), dict) else {}
    args = prov.get('arguments') if isinstance(prov.get('arguments'), dict) else {}
    sym = None
    for d in reversed(trail):
        if isinstance(d.get('symbol'), str) and d['symbol'].strip():
            sym = d['symbol']; break
    if sym is None:
        sym = prov.get('symbol') or args.get('symbol') or artifact.get('symbol')

    lane = None
    for i, part in enumerate(parts[:-1]):
        if part == 'measurements' and parts[i + 1].lower() in LANES:
            lane = parts[i + 1].lower()
        elif part == 'inputs' and ':' in parts[i + 1]:
            cand = parts[i + 1].split(':', 1)[1].lower()
            if cand in LANES:
                lane = cand
    if lane is None:
        for d in reversed(trail):
            cand = d.get('lane') or d.get('timeframe')
            if isinstance(cand, str) and cand.strip():
                lane = cand.lower(); break
    if lane is None:
        cand = prov.get('lane') or args.get('timeframe') or args.get('lane') or prov.get('period') or artifact.get('lane')
        if isinstance(cand, str) and cand.strip():
            lane = cand.lower()
    if lane is None and parts:
        for suf in ('15m', '1h', '4h', '1d'):
            if parts[-1].lower().endswith('_' + suf):
                lane = suf; break
    return sym, lane


# CollectorV4 lane resolution mapping:
# - profile rows are exact 15m ladders -> structural lane '15m'
# - daily rollups are 1d -> structural lane '1d'
# - benchmark rows hold 1m bars (sealed in 15m segments) -> resolution '1m',
#   NOT structural '15m' (must never satisfy a '15m' binding!)
# - flow/focus are 5m supporting summaries (not structural bar-grid lanes).
_V4_LANE_ALIASES = {'profile': '15m', 'daily': '1d'}
_V4_NON_STRUCTURAL_RESOLUTIONS = {'benchmark': '1m', 'flow': '5m', 'focus': '5m'}


def _resolve_lane_token(tok):
    if not isinstance(tok, str):
        return tok
    low = tok.strip().lower()
    if low in _V4_LANE_ALIASES:
        return _V4_LANE_ALIASES[low]
    if low in _V4_NON_STRUCTURAL_RESOLUTIONS:
        return _V4_NON_STRUCTURAL_RESOLUTIONS[low]
    return low


def _binding(b, label, symbol, expected_level, hs, reader, blockers):
    if not isinstance(b, dict) or set(b) != {'handle_id', 'field', 'symbol', 'lane'}:
        raise ValueError(f'{label}: exact binding fields required')
    h = b['handle_id']; field = text(b['field'], label + ' field')
    _blane = _resolve_lane_token(b['lane']) if isinstance(b.get('lane'), str) else b.get('lane')
    if h not in hs or b['symbol'] != symbol or (b['lane'] is not None and _blane not in LANES):
        raise ValueError(f'{label}: binding identity mismatch (lane={b.get("lane")!r} resolves to {_blane!r})')
    # Only simple exact paths, not Python, shell, expression or JSONPath execution.
    if not re.fullmatch(r'[A-Za-z0-9_.:-]+', field) or '..' in field:
        raise ValueError('invalid field path')
    if reader is None or not reader.inspect(h)['eligible']:
        blockers.append(f'{label}: unresolved or ineligible binding {h}'); return
    from intelligence_state import _trusted_numeric_tolerances
    try:
        artifact = reader.artifact(h)
        value, trail, parts = _walk_bound_field(artifact, field)
        for d in trail:
            if d.get('status') in ist.INELIGIBLE_STATUSES or d.get('isError') is True:
                raise ValueError(f"ineligible row status={d.get('status')!r}")
            for ck in ('last_close_ms', 'observed_ms', 'fetchedAt', 'retrieved_ms', 'created_ms','available_ms','cutoff_ms'):
                cv = d.get(ck)
                if type(cv) is int and (cv < 0 or cv > reader.decision_ms):
                    raise ValueError(f'future or invalid clock {ck}')
        val = number(value, label + ' source')
        observed_symbol, observed_lane = _extract_symbol_and_lane(artifact, trail, parts)
        if observed_symbol != symbol:
            raise ValueError('source symbol unproven or mismatched')
        _obs_lane = _resolve_lane_token(observed_lane) if observed_lane is not None else None
        if b['lane'] is None:
            if observed_lane is not None:
                raise ValueError(f'source carries bar lane {observed_lane!r}; binding lane cannot be null')
        elif _obs_lane != _blane:
            raise ValueError(f'source lane unproven or mismatched: expected {b["lane"]!r} ({_blane!r}), got {observed_lane!r} ({_obs_lane!r})')
        rel, abs_ = _trusted_numeric_tolerances(field)
        # WP4 4.07: Bounded display-rounding tolerance (1e-5 = 0.1 bps, still << 1 exchange tick)
        # prevents false rejections on 4-decimal vs 7-decimal price bindings (e.g. 93.3228 vs 93.3227518).
        eff_rel = max(rel, 1e-5)
        if not math.isclose(val, expected_level, rel_tol=eff_rel, abs_tol=abs_):
            raise ValueError(f'source numeric mismatch (bound={val}, draft={expected_level}, rel_tol={eff_rel})')
    except (KeyError, IndexError, ValueError, TypeError) as exc:
        blockers.append(f'{label}: binding failed: {exc}')


def _extract_execution_estimate(art, symbol, notional):
    """Extract executionEstimate for symbol/notional from either Basis orderbook_read or native L2 depth artifacts."""
    def exact(ee):
        if not isinstance(ee,dict):return False
        sides=[ee.get(k) for k in ('buy','sell') if isinstance(ee.get(k),dict)]
        if not sides:return False
        try:return all(math.isclose(float(x.get('requestedNotionalQuote',x.get('notional_usd',ee.get('notional_usd',-1)))),notional,rel_tol=1e-4,abs_tol=1e-4) for x in sides)
        except (TypeError,ValueError):return False
    containers=[art]
    for row in art.get('rows') or []:
        if not isinstance(row,dict):continue
        containers.append(row)
        val=row.get('value')
        if isinstance(val,dict):
            if val.get('isError') is True:continue
            containers.append(val)
            containers.extend(it for it in val.get('items',[]) if isinstance(it,dict))
    for c in containers:
        if c.get('symbol')!=symbol:continue
        for tier in c.get('tiers') or []:
            if isinstance(tier,dict) and exact(tier):
                return tier,c.get('method') or 'native_l2_depth'
    for c in containers:
        if c.get('symbol')!=symbol:continue
        ee=c.get('executionEstimate')
        if exact(ee):return ee,c.get('method') or ('basis_orderbook_read' if 'fetchedAt' in c or (art.get('provenance') or {}).get('name')=='orderbook_read' else 'native_l2_depth')
    return None,None


def _reconcile_slippage(sl, fr, symbol, hs, reader, blockers):
    h = sl.get('evidence_handle')
    if h not in hs:
        raise ValueError('slippage evidence missing from supporting handles')
    if reader is None:
        blockers.append(f'slippage: unresolved or ineligible evidence {h}')
        return
    meta = reader.inspect(h)
    if not meta['eligible']:
        blockers.append(f'slippage: unresolved or ineligible evidence {h}')
        return
    if sl.get('live_observed_ms') is not None:
        lom = sl['live_observed_ms']
        if type(lom) is not int or lom < meta['cutoff_ms'] or lom > reader.decision_ms:
            blockers.append(f'slippage: invalid/future or pre-cutoff live_observed_ms in {h}')
            return
    try:
        art = reader.artifact(h)
        notional = number(sl.get('notional_usd'), 'notional_usd', positive=True)
        ee, method = _extract_execution_estimate(art, symbol, notional)
        if ee is None:
            blockers.append(f'slippage: {h} lacks orderbook executionEstimate for {symbol}')
            return
        if sl.get('live_observed_ms') is not None:
            # Match the actual measurement rather than a caller-invented timestamp.
            candidates=[art]
            for row in art.get('rows') or []:
                if isinstance(row,dict):
                    candidates.append(row)
                    v=row.get('value')
                    if isinstance(v,dict):
                        candidates.append(v);candidates.extend(i for i in v.get('items',[]) if isinstance(i,dict))
            source_times=set()
            for row in candidates:
                if row.get('symbol')==symbol and (row.get('executionEstimate')==ee or ee in (row.get('tiers') or [])):
                    for k in ('live_observed_ms','observed_ms','fetchedAt'):
                        if type(row.get(k)) is int:source_times.add(row[k])
            if not source_times or sl['live_observed_ms'] not in source_times:
                blockers.append(f'slippage: live_observed_ms is not the bound measurement clock in {h}');return
        if sl.get('method') is not None and method is not None and sl['method'] != method:
            blockers.append(f'slippage: method mismatch ({sl["method"]} vs {method}) in {h}')
            return
        for side_key, bps_key in (('buy', 'buy_bps'), ('sell', 'sell_bps')):
            if sl.get(bps_key) is None:
                continue
            se = ee.get(side_key)
            if not isinstance(se, dict):
                blockers.append(f'slippage: {h} missing executionEstimate.{side_key}'); return
            req_notional = se.get('requestedNotionalQuote', se.get('notional_usd', -1))
            if not math.isclose(float(req_notional), notional, rel_tol=1e-4, abs_tol=1e-4):
                blockers.append(f'slippage: {side_key} notional mismatch vs {h}'); return
            covered = se.get('fullyCoveredByObservedDepth', se.get('fully_covered'))
            if covered is not True:
                blockers.append(f'slippage: {side_key} not fully covered by observed depth in {h}'); return
            obs_bps = se.get('adverseSlippageBpsFromMid', se.get('adverse_bps_from_mid'))
            if obs_bps is None or not math.isclose(float(obs_bps), float(sl[bps_key]), rel_tol=1e-4, abs_tol=1e-4):
                blockers.append(f'slippage: {bps_key} mismatch vs adverseSlippageBpsFromMid in {h}'); return
        if fr.get('slippage_includes_spread') is not True:
            blockers.append('slippage: orderbook_read adverseSlippageBpsFromMid already includes half-spread; set slippage_includes_spread=true')
    except (KeyError, IndexError, ValueError, TypeError) as exc:
        blockers.append(f'slippage: provider-field reconciliation failed: {exc}')


def _reconcile_funding(fu, symbol, hs, reader, blockers):
    h = fu.get('evidence_handle')
    if h not in hs:
        raise ValueError('funding handle missing')
    if reader is None or not reader.inspect(h)['eligible']:
        blockers.append(f'funding: unresolved or ineligible evidence {h}')
        return
    try:
        art = reader.artifact(h)
        prov = art.get('provenance') or {}
        if prov.get('tool') == 'basis_specialist' and prov.get('name') == 'market_derivatives':
            items = (art.get('rows') or [{}])[0].get('value', {}).get('items') or []
            item = next((it for it in items if isinstance(it, dict) and it.get('symbol') == symbol and isinstance(it.get('funding'), dict)), None)
            if item is None:
                blockers.append(f'funding: {h} lacks market_derivatives funding for {symbol}'); return
            fd = item['funding']
            if not math.isclose(float(fd['intervalHours']), float(fu['cadence_hours']), rel_tol=1e-6, abs_tol=1e-6):
                blockers.append(f'funding: cadence_hours mismatch vs intervalHours={fd["intervalHours"]} in {h}'); return
            rk = str(fu.get('rate_kind', '')).lower()
            candidates = [float(fd['lastSettledRate']) * 100.0] if ('settled' in rk or 'last' in rk) else [float(fd['currentPercent']), float(fd['lastSettledRate']) * 100.0]
            if not any(math.isclose(float(fu['rate_pct']), c, rel_tol=1e-4, abs_tol=1e-6) for c in candidates):
                blockers.append(f'funding: rate_pct mismatch vs {h}'); return
        elif prov.get('tool') in ('normalized_positioning_snapshot', 'broad_positioning_survey', 'targeted_positioning'):
            row = next((r for r in (art.get('rows') or []) if isinstance(r, dict) and r.get('symbol') == symbol), None)
            if row is None:
                blockers.append(f'funding: {h} lacks row for {symbol}'); return
            snap = row.get('indicative_snapshot') if prov.get('tool') == 'targeted_positioning' and isinstance(row.get('indicative_snapshot'), dict) else row
            if not snap.get('cadence_verified') or snap.get('funding_interval_hours') is None:
                blockers.append(f'funding: {h} has unverified or null funding_interval_hours for {symbol}; never default to 8h'); return
            if not math.isclose(float(snap['funding_interval_hours']), float(fu['cadence_hours']), rel_tol=1e-6, abs_tol=1e-6):
                blockers.append(f'funding: cadence_hours mismatch vs funding_interval_hours={snap["funding_interval_hours"]} in {h}'); return
            candidates = []
            if snap.get('indicative_funding_rate_pct') is not None:
                candidates.append(float(snap['indicative_funding_rate_pct']))
            sf = row.get('settled_funding') if isinstance(row.get('settled_funding'), dict) else {}
            if sf.get('status') == 'evaluated':
                for s_row in (sf.get('rows') or []):
                    if isinstance(s_row, dict) and s_row.get('symbol') == symbol:
                        fr_v = (s_row.get('observation') or {}).get('fundingRate')
                        if fr_v is not None:
                            candidates.append(float(fr_v) * 100.0)
            if not candidates or not any(math.isclose(float(fu['rate_pct']), c, rel_tol=1e-4, abs_tol=1e-6) for c in candidates):
                blockers.append(f'funding: rate_pct mismatch vs {h}'); return
        elif prov.get('tool') == 'positioning_raw' and prov.get('kind') == 'funding':
            row = next((r for r in (art.get('rows') or []) if isinstance(r, dict) and r.get('symbol') == symbol), None)
            if row is None:
                blockers.append(f'funding: {h} lacks row for {symbol}'); return
            rate_pct = float((row.get('observation') or {})['fundingRate']) * 100.0
            if not math.isclose(float(fu['rate_pct']), rate_pct, rel_tol=1e-4, abs_tol=1e-6):
                blockers.append(f'funding: rate_pct mismatch vs {h}'); return
            blockers.append('funding: positioning_raw lacks intervalHours cadence; reconcile cadence against market_derivatives')
        else:
            blockers.append(f'funding: unsupported provider artifact format in {h}')
    except (KeyError, IndexError, ValueError, TypeError) as exc:
        blockers.append(f'funding: provider-field reconciliation failed: {exc}')


def _condition_refs(node, hs, reader, blockers):
    if node is None: return
    if node['kind'] in ('all', 'any'):
        for c in node['conditions']: _condition_refs(c, hs, reader, blockers)
    elif node['kind'] == 'price':
        if node['reference_handle'] not in hs:
            raise ValueError('condition reference must be in supporting handles')
        if node.get('binding') is not None:
            _binding(node['binding'], f"condition:{node['op']}:{node['level']}", node['symbol'], node['level'], hs, reader, blockers)


def _scenario(s, o, hs, reader, blockers):
    if not isinstance(s,dict): raise ValueError('scenario must be object')
    identifier(s.get('scenario_id'),'scenario_id'); text(s.get('rationale'),'scenario rationale')
    if s.get('direction') not in ('long','short'): raise ValueError('scenario direction required')
    if o['direction'] in ('long','short') and s['direction']!=o['direction']: raise ValueError('scenario direction contradicts opportunity')
    entry=s.get('entry_region'); inv=s.get('invalidation'); refs=s.get('references')
    if not isinstance(entry,dict) or not isinstance(inv,dict) or not isinstance(refs,list): raise ValueError('scenario region/invalidation/references required')
    text(entry.get('basis'),'entry basis'); text(entry.get('condition'),'entry condition')
    text(inv.get('basis'),'invalidation basis'); text(inv.get('condition'),'invalidation condition')
    if inv.get('observation_type') not in ('closed_bar','live_snapshot','qualitative'): raise ValueError('invalidation observation type required')
    if inv['observation_type']=='closed_bar' and inv.get('lane') not in LANES: raise ValueError('closed-bar invalidation lane required')
    if inv['observation_type']=='live_snapshot' and inv.get('lane') is not None: raise ValueError('live invalidation cannot be closed-bar lane')
    for r in refs:
        if not isinstance(r,dict) or r.get('role') not in ('obstacle','destination','other'): raise ValueError('reference role invalid')
        text(r.get('basis'),'reference basis')
        if r['role']=='destination':text(r.get('condition'),'conditional destination path')
    if inv.get('level') is None:
        # Qualitative or zonal analytical invalidation may not yield point risk geometry.
        blockers.append('scenario has no fixed analytical invalidation level; point-risk geometry unavailable')
        for r in refs: number(r.get('level'),'reference',positive=True)
        lo=number(entry.get('low'),'entry low',positive=True); hi=number(entry.get('high'),'entry high',positive=True)
        if lo>hi:raise ValueError('entry region reversed')
        g=None
    else:
        g=geometry(s['direction'],entry.get('low'),entry.get('high'),inv['level'],refs)
        if not g['risk_positive_entire_region']:blockers.append('nonpositive structural risk inside entry region')
        if not any(r['role'] in ('obstacle','destination') and any(x['id']==r['id'] and x['relation']=='ahead_entire_region' for x in g['references']) for r in refs):blockers.append('no forward reference across entire entry region')
        for label,level,source in [('invalidation',inv['level'],inv)]+[(r['id'],r['level'],r) for r in refs]:
            if source.get('binding') is None: blockers.append(f'{label}: exact source binding not supplied')
            else: _binding(source['binding'],label,o['symbol'],level,hs,reader,blockers)
    if not refs: blockers.append('no meaningful obstacle/destination evidence specified')
    # Entry is an analyst hypothesis, not a quoted price. Record origin evidence separately.
    origin=entry.get('origin_handles')
    if not _handle_list(origin,'entry origin handles')<=hs:raise ValueError('entry origin handles outside supporting evidence')
    out={'scenario_id':s['scenario_id'],'geometry':g,'friction':None,'net_sensitivity':None}
    if s.get('entry_sequence') is not None:
        sequence = s['entry_sequence']
        validate_entry_sequence(sequence, o['symbol'])
        for stage in sequence['stages']:
            _condition_refs(stage['when'], hs, reader, blockers)
        out['entry_sequence_stage_ids'] = [stage['id'] for stage in sequence['stages']]
    fr=s.get('friction')
    if fr is not None:
        if not isinstance(fr,dict):raise ValueError('friction object required')
        for bad_k in ('fee','fee_bps','fee_pct','fee_rt_pct','spread','spread_bps','extra_spread_pct'):
            if bad_k in fr: raise ValueError(f'ambiguous or unsupported friction unit key: {bad_k}')
        sl=fr.get('slippage')
        if not isinstance(sl,dict):raise ValueError('slippage object required')
        for bad_k in ('buy','sell','buy_pct','sell_pct','slippage_bps','slippage_pct'):
            if bad_k in sl: raise ValueError(f'ambiguous or unsupported slippage unit key: {bad_k}')
        slippage_blockers_before=len(blockers)
        if sl.get('status')=='measured':
            _reconcile_slippage(sl, fr, o['symbol'], hs, reader, blockers)
        slippage_qualified=(sl.get('status')=='measured' and len(blockers)==slippage_blockers_before)
        carry=None
        if fr.get('funding') is not None:
            fu=fr['funding']; text(fu.get('rate_kind'),'funding rate kind')
            for bad_k in ('rate','rate_bps'):
                if bad_k in fu: raise ValueError(f'ambiguous or unsupported funding unit key: {bad_k}')
            carry=carry_sensitivity(s['direction'],fu.get('rate_pct'),fu.get('cadence_hours'),fu.get('settlements'))
            if fu.get('horizon_ms') is not None:
                carry=dict(carry,settlement_bounds=settlements_for_horizon(fu['horizon_ms'],fu['cadence_hours']))
            _reconcile_funding(fu, o['symbol'], hs, reader, blockers)
        out['carry']=carry
        out['friction']=reference_friction(s['direction'],sl,fee_rt_bps=fr.get('fee_rt_bps_assumed'),carry_cost_pct=carry['cost_pct'] if carry else None,extra_spread_bps=fr.get('extra_spread_bps_assumed'),slippage_includes_spread=fr.get('slippage_includes_spread'))
        if g is not None:
            if slippage_qualified:
                by_ref={}
                obs_candidates=[r for r in refs if r.get('role')=='obstacle']
                if s['direction']=='long':
                    ahead=[r for r in obs_candidates if r['level']>entry['high']]
                    first_obs=min(ahead,key=lambda r: r['level']-entry['high']) if ahead else (min(obs_candidates,key=lambda r: abs(r['level']-entry['high'])) if obs_candidates else None)
                else:
                    ahead=[r for r in obs_candidates if r['level']<entry['low']]
                    first_obs=max(ahead,key=lambda r: r['level']) if ahead else (min(obs_candidates,key=lambda r: abs(r['level']-entry['low'])) if obs_candidates else None)
                cs_ref_id=(s.get('cost_sensitivity') or {}).get('reference_id') if isinstance(s.get('cost_sensitivity'),dict) else None
                dest_ref=next((r for r in refs if cs_ref_id and r.get('id')==cs_ref_id),None) or next((r for r in refs if r.get('role')=='destination'),None)
                if first_obs is not None:
                    obs_net=slippage_only_adjusted_geometry(s['direction'],entry['low'],entry['high'],inv['level'],first_obs['level'],out['friction'])
                    obs_net['reference_id']=first_obs.get('id')
                    obs_net['role']='obstacle'
                    by_ref['first_obstacle']=obs_net
                if dest_ref is not None:
                    dest_net=slippage_only_adjusted_geometry(s['direction'],entry['low'],entry['high'],inv['level'],dest_ref['level'],out['friction'])
                    dest_net['reference_id']=dest_ref.get('id')
                    dest_net['role']='destination'
                    by_ref['destination']=dest_net
                primary=by_ref.get('destination') or by_ref.get('first_obstacle')
                if primary is not None:
                    inner_status=primary.get('status')
                    is_complete_rt=(inner_status=='slippage_only_evaluated' or (inner_status not in ('partial','unavailable') and primary.get('slippage_only_net_r') is not None))
                    eff_status='qualified_slippage_only' if is_complete_rt else (inner_status or 'partial')
                    out['slippage_only_net_sensitivity']={
                        **primary,
                        'status':eff_status,
                        'scope':'reference_notional_only_not_universal',
                        'by_reference':by_ref,
                    }
            else:
                out['slippage_only_net_sensitivity']={
                    'status':'unqualified',
                    'reason':'slippage_measurement_unreconciled_or_unmeasured',
                    'scope':'reference_notional_only_not_universal',
                }
    # A separate explicitly assumed favorable/adverse cost path, not claimed actual fill.
    if s.get('cost_sensitivity') is not None and g is not None:
        cs=s['cost_sensitivity']; text(cs.get('assumption'),'cost sensitivity assumption')
        for bad_k in ('favorable_cost','adverse_cost','favorable_cost_bps','adverse_cost_bps'):
            if bad_k in cs: raise ValueError(f'ambiguous or unsupported cost_sensitivity unit key: {bad_k}')
        dest=next((r['level'] for r in refs if r['id']==cs.get('reference_id')),None)
        if dest is None:raise ValueError('cost scenario reference unknown')
        out['net_sensitivity']=adjusted_geometry(s['direction'],entry['low'],entry['high'],inv['level'],dest,cs.get('favorable_cost_pct'),cs.get('adverse_cost_pct'))
    # WP14: optional read-only multi-path scenario economics summary (never authorizes execution).
    mp_cfg = s.get('multipath')
    if mp_cfg is not None:
        if not isinstance(mp_cfg, dict):
            raise ValueError('multipath must be object')
        if inv.get('level') is None:
            blockers.append('multipath economics unavailable: fixed analytical invalidation level missing')
        else:
            fo_id = mp_cfg.get('first_obstacle_id')
            do_id = mp_cfg.get('distant_objective_id')
            fo_ref = next((r for r in refs if fo_id and r.get('id') == fo_id), None) or next((r for r in refs if r.get('role') == 'obstacle'), None)
            do_ref = next((r for r in refs if do_id and r.get('id') == do_id), None) or next((r for r in refs if r.get('role') == 'destination'), None)
            if fo_ref is None:
                blockers.append('multipath economics unavailable: first_obstacle reference missing')
            else:
                entry_mid = (number(entry['low'], 'entry low', positive=True) + number(entry['high'], 'entry high', positive=True)) / 2.0
                inv_mech = inv.get('observation_type') if inv.get('observation_type') in ('closed_bar', 'live_snapshot', 'qualitative') else 'stop_order'
                if mp_cfg.get('invalidation_mechanism') in ('stop_order', 'closed_bar', 'live_snapshot', 'qualitative'):
                    inv_mech = mp_cfg['invalidation_mechanism']
                fr_dict = out.get('friction') if isinstance(out.get('friction'), dict) else {}
                carry_dict = out.get('carry') if isinstance(out.get('carry'), dict) else {}
                mp_res = evaluate_multipath_scenario(
                    s['direction'],
                    entry_mid,
                    inv['level'],
                    fo_ref['level'],
                    distant_objective=(do_ref['level'] if do_ref is not None else None),
                    executable_stop=mp_cfg.get('executable_stop'),
                    invalidation_mechanism=inv_mech,
                    partial_exit_fraction=mp_cfg.get('partial_exit_fraction', 0.5),
                    after_partial_stop=mp_cfg.get('after_partial_stop'),
                    expiry_exit_price=mp_cfg.get('expiry_exit_price'),
                    expiry_horizon_hours=mp_cfg.get('expiry_horizon_hours'),
                    fee_rt_bps=fr_dict.get('fee_assumption_bps_rt'),
                    slippage=(fr.get('slippage') if isinstance(fr, dict) and isinstance(fr.get('slippage'), dict) and fr['slippage'].get('status') == 'measured' else None),
                    extra_spread_bps=(fr.get('extra_spread_bps_assumed') if isinstance(fr, dict) else None),
                    slippage_includes_spread=(fr.get('slippage_includes_spread') if isinstance(fr, dict) else None),
                    funding_rate_pct=(carry_dict.get('rate_pct') if carry_dict else None),
                    funding_cadence_hours=(carry_dict.get('cadence_hours') if carry_dict else None),
                    funding_settlements=(carry_dict.get('settlements') if carry_dict else None),
                    symbol=o['symbol'],
                    notional_usd=mp_cfg.get('notional_usd'),
                    max_risk_usd=mp_cfg.get('max_risk_usd'),
                    tick_size=mp_cfg.get('tick_size'),
                    lot_size=mp_cfg.get('lot_size'),
                    min_notional_usd=mp_cfg.get('min_notional_usd'),
                    filter_source=mp_cfg.get('filter_source'),
                    first_obstacle_is_mandatory_target=bool(mp_cfg.get('first_obstacle_is_mandatory_target', False)),
                )
                out['multipath_economics'] = mp_res
    return out


def _validate_visual_records(records, symbol, hs, blockers):
    if not isinstance(records, list):
        raise ValueError('visual_records must be a list')
    for idx, vr in enumerate(records):
        if not isinstance(vr, dict):
            raise ValueError(f'visual_records[{idx}] must be an object')
        if vr.get('symbol') != symbol:
            raise ValueError(f'visual_records[{idx}]: symbol mismatch')
        if vr.get('lane') not in LANES:
            raise ValueError(f'visual_records[{idx}]: invalid lane')
        sha = vr.get('chart_sha256')
        if not isinstance(sha, str) or not re.fullmatch(r'[a-f0-9]{64}', sha):
            raise ValueError(f'visual_records[{idx}]: 64-hex chart_sha256 required')
        text(vr.get('observation'), f'visual_records[{idx}].observation')
        if type(vr.get('material_change')) is not bool:
            raise ValueError(f'visual_records[{idx}]: material_change bool required')
        if vr['material_change']:
            adj = vr.get('adjudication')
            if not isinstance(adj, dict):
                blockers.append(f'visual_records[{idx}]: material visual change missing numerical adjudication')
                continue
            if adj.get('verdict') not in ('confirmed', 'refuted_by_exact_math', 'preserved_as_unresolved_tension'):
                raise ValueError(f'visual_records[{idx}]: invalid adjudication verdict')
            _text_list(adj.get('numerical_checks'), f'visual_records[{idx}].numerical_checks')
            adj_hs = _handle_list(adj.get('supporting_handles'), f'visual_records[{idx}].supporting_handles')
            if not adj_hs <= hs:
                raise ValueError(f'visual_records[{idx}]: adjudication handles outside supporting_handles')


def _release_at_least_v13(version):
    if not isinstance(version,str):return False
    m=re.match(r'^(\d+)\.(\d+)\.(\d+)',version)
    return bool(m) and (int(m.group(1)),int(m.group(2)),int(m.group(3)))>=(1,3,0)


def normalize_prior_revisions(draft, prior_revisions_by_id):
    """Deterministically bump opportunity revisions (and matching book_views.scenario_refs) above prior published revisions (WP4 4.06)."""
    bumped = {}
    if not isinstance(draft, dict) or not isinstance(prior_revisions_by_id, dict):
        return bumped
    for opp in draft.get('opportunities') or ():
        if not isinstance(opp, dict):
            continue
        oid = opp.get('opportunity_id')
        if oid in prior_revisions_by_id and type(prior_revisions_by_id[oid]) is int:
            prev_rev = int(prior_revisions_by_id[oid])
            cur_rev = opp.get('revision')
            if type(cur_rev) is not int or cur_rev <= prev_rev:
                new_rev = prev_rev + 1
                opp['revision'] = new_rev
                bumped[oid] = {'from': cur_rev, 'to': new_rev, 'prior_published': prev_rev}
    if bumped and isinstance(draft.get('book_views'), dict):
        for bk_entry in draft['book_views'].values():
            if not isinstance(bk_entry, dict):
                continue
            for sr in bk_entry.get('scenario_refs') or ():
                if isinstance(sr, dict) and sr.get('opportunity_id') in bumped:
                    sr['revision'] = bumped[sr['opportunity_id']]['to']
    return bumped


def validate_draft(obj, context, *, reader=None, known_prior_ids=(), authorized_handles=(), chart_verifier=None, require_two_book=None, expected_base_state_revision=None, prior_revisions_by_id=None):
    """Returns diagnostic receipt, not permission to publish or trade.
    Preparation suitability is agent judgment. Offline output remains unroutable.
    Owner-enforced Two-Book (v1.3): when the host binds ``require_two_book``
    (or a >=1.3 release_version in context), every opportunity must carry a
    horizon_profile and the draft must declare complete book_views. The draft
    itself cannot opt out; RC3-era contexts without the host flag are unchanged.
    """
    if require_two_book is None:
        require_two_book=bool(context.get('require_two_book')) or _release_at_least_v13(context.get('release_version'))
    elif type(require_two_book) is not bool:
        raise ValueError('require_two_book must be boolean')
    if not isinstance(obj,dict) or obj.get('schema')!=SCHEMA:raise ValueError('unsupported C04 draft schema')
    _walk(obj)
    identifier(obj.get('c04_run_id'),'c04_run_id')
    if obj.get('source_run_id')!=context['source_run_id'] or obj.get('source_cutoff_ms')!=context['source_cutoff_ms'] or obj.get('source_handover_sha256')!=context['handover_sha256']:
        raise ValueError('source identity mismatch')
    decision=ms(obj.get('decision_ms'),'decision_ms')
    if decision<context['source_cutoff_ms']:raise ValueError('decision precedes source cutoff')
    if reader is not None and reader.decision_ms!=decision:raise ValueError('reader and decision clocks differ')
    if context.get('decision_ms') is not None and context['decision_ms']!=decision:raise ValueError('prepared context decision clock differs')
    if type(obj.get('base_state_revision')) is not int or obj['base_state_revision']<0:raise ValueError('nonnegative base revision required; 0 for offline')
    exp_rev = expected_base_state_revision if expected_base_state_revision is not None else context.get('base_state_revision')
    if exp_rev is not None:
        if type(exp_rev) is not int or exp_rev < 0:
            raise ValueError('expected_base_state_revision must be non-negative int')
        if exp_rev > 0 and obj['base_state_revision'] != exp_rev:
            raise ValueError(f"base_state_revision mismatch: draft has {obj['base_state_revision']}, authoritative state is {exp_rev}")
    text(obj.get('comparison_summary'),'comparison summary')
    items=obj.get('opportunities')
    if not isinstance(items,list):raise ValueError('opportunities list required')
    inherited={x['opportunity_id']:x for x in context['candidates']}
    ids=set(); derived=[]; requested=0
    known_handles=permitted_evidence_scope(context, reader=reader, authorized_handles=authorized_handles)
    for o in items:
        if not isinstance(o,dict):raise ValueError('opportunity must be object')
        oid=identifier(o.get('opportunity_id'),'opportunity id')
        if oid in ids:raise ValueError('duplicate opportunity id')
        ids.add(oid); symbol=text(o.get('symbol'),'symbol'); text(o.get('horizon'),'horizon')
        if o.get('direction') not in ('long','short','two_sided','uncertain'):raise ValueError('invalid direction')
        for key,values in [('attention',ATTENTION),('preparation',PREPARATION),('market_readiness',READINESS),('disposition',DISPOSITION)]:
            if o.get(key) not in values:raise ValueError(f'invalid {key}')
        if o.get('evidence_need') is not None:
            if o['evidence_need'] not in ('native_sufficient','specialist_enhanced','specialist_required'):
                raise ValueError(f"invalid evidence_need: {o['evidence_need']!r}")
        for k in ('thesis','development','comparison','timing','negative_knowledge'):
            text(o.get(k),k)
        _text_list(o.get('rivals'),'rivals',True); _text_list(o.get('limitations'),'limitations',True)
        hs=_handle_list(o.get('supporting_handles'),'supporting_handles',True)
        if not hs<=known_handles:raise ValueError('unknown supporting handles')
        source=o.get('source_opportunity_ids')
        _text_list(source,'source opportunity ids',True)
        if any(x not in inherited or inherited[x]['symbol']!=symbol for x in source):raise ValueError('source opportunity identity mismatch')
        if not source:text(o.get('new_hypothesis_basis'),'new hypothesis basis')
        if type(o.get('revision')) is not int or o['revision']<1:raise ValueError('positive opportunity revision required')
        if isinstance(prior_revisions_by_id, dict) and oid in prior_revisions_by_id:
            prev_r = int(prior_revisions_by_id[oid])
            if o['revision'] <= prev_r:
                raise ValueError(
                    f"opportunity '{oid}' revision {o['revision']} must exceed prior published revision {prev_r} "
                    f"(bump to {prev_r + 1}); validate_draft enforces revisions strictly while write-bundle auto-bumps "
                    "against prior intelligence_state.json"
                )
        hp=o.get('horizon_profile')
        if require_two_book and hp is None:raise ValueError(f'v1.3 owner-enforced Two-Book: opportunity {oid} requires horizon_profile')
        if hp is not None:
            if not isinstance(hp,dict):raise ValueError('horizon_profile must be object')
            if hp.get('book') not in BOOK_LANES:raise ValueError('horizon_profile.book must be swing or tactical')
            if hp.get('structural_lane') not in LANES:raise ValueError('horizon_profile.structural_lane must be valid lane')
            if hp.get('execution_lane') is not None and hp.get('execution_lane') not in LANES:raise ValueError('horizon_profile.execution_lane must be valid lane')
        pred=o.get('predecessor_id')
        if pred is not None:
            identifier(pred,'predecessor id')
            if pred==oid:raise ValueError('self predecessor')
            text(o.get('evolution_reason'),'evolution reason')
        deps=o.get('dependency_links')
        if not isinstance(deps,list):raise ValueError('dependency links list required')
        for d in deps:
            if not isinstance(d,dict) or d.get('kind') not in ('benchmark_regime','sector','cluster','independent','evidence','other'):raise ValueError('invalid dependency kind')
            text(d.get('ref'),'dependency reference')
        blockers=[]; routing=[]
        conditions=o.get('conditions')
        if not isinstance(conditions,dict) or set(conditions)!={'wake','readiness','invalidation','expiry'}:raise ValueError('four distinct condition groups required')
        for k,v in conditions.items():
            if v is not None:validate_condition(v,allow_clock=k in ('wake','expiry'),allow_evidence=k == 'readiness');_condition_refs(v,hs,reader,blockers)
        if o.get('visual_records') is not None:
            _validate_visual_records(o['visual_records'], symbol, hs, blockers)
            for vr in o['visual_records']:
                if chart_verifier is None:
                    routing.append('visual chart/measurement receipt not host verified')
                else:
                    routing.extend(chart_verifier(vr,hs))
        if not hs:blockers.append('no supporting evidence handles')
        if reader is None:routing.append('degraded report chronology unverified; no source-derived observation/availability watermark; post-anchor evidence may not be used as at-anchor fact')
        for h in sorted(hs):
            if reader is None or not reader.inspect(h)['eligible']:blockers.append(f'evidence unresolved or ineligible: {h}')
            if reader is None:routing.append(f'decision-clock eligibility unverified: {h}')
            else:
                m=reader.inspect(h)
                if not m.get('eligible'):routing.append(f'decision-clock/evidence eligibility unresolved: {h}')
        scenarios=o.get('scenarios')
        if not isinstance(scenarios,list):raise ValueError('scenarios list required')
        computed=[_scenario(s,o,hs,reader,blockers) for s in scenarios]
        scenario_contracts=[]
        for s, derived_scenario in zip(scenarios, computed):
            sb=contract_blockers(s,symbol=o['symbol'])
            seq = s.get('entry_sequence')
            expiry = (s.get('conditions') or conditions).get('expiry')
            if seq and isinstance(expiry, dict) and expiry.get('kind') == 'clock_at_or_after':
                from c04_conditions import sequence_stage_lane
                from structural_evidence import LANE_MS
                earliest = decision
                for stage in seq['stages']:
                    lane_ms = LANE_MS.get(sequence_stage_lane(stage['when']))
                    if lane_ms is None:
                        earliest = None
                        break
                    earliest = (((earliest + 1) // lane_ms) + 1) * lane_ms - 1
                if earliest is not None:
                    derived_scenario['forward_sequence_earliest_completion_ms'] = earliest
                    if earliest >= expiry['at_ms']:
                        sb.append('new forward entry sequence cannot complete before authored expiry')
            multipath = derived_scenario.get('multipath_economics')
            if multipath and multipath.get('disposition') == 'rejected':
                sb.append('multipath economics reject this geometry')
            validate_obligation_bindings(s.get('c05_obligation_bindings'), o.get('c05_obligations'),
                                         s.get('conditions') or conditions, s.get('entry_sequence'))
            if s.get('conditions') is not None:
                for k,v in s['conditions'].items():_condition_refs(v,hs,reader,blockers)
                # Validate authored capability, unit, size and side with the same
                # contract that will compile this scenario before it is published.
                from c05_compiler import readiness_metric_specifications
                try:
                    readiness_metric_specifications({'strategy_source': {
                        'symbol': symbol, 'direction': s['direction'],
                        'typed_conditions': s['conditions'], 'entry_sequence': s.get('entry_sequence'),
                    }})
                except (ValueError, TypeError, KeyError) as exc:
                    sb.append(f'uncallable readiness evidence: {exc}')
            # Explicit scenario-specific professional conditions, not legacy opportunity-level claims.
            scenario_contracts.append({'scenario_id':s['scenario_id'],'contract_blockers':sb,'production_routable':False})
        if len({x['scenario_id'] for x in computed})!=len(computed):raise ValueError('duplicate scenario id')
        want=o['preparation'] in ('suitable_now','suitable_conditional')
        if want:
            requested+=1
            for sc in scenario_contracts:routing.extend(f"{sc['scenario_id']}: {b}" for b in sc['contract_blockers'])
            if o['direction']=='two_sided':
                if len({s['direction'] for s in scenarios})<2:routing.append('two-sided preparation requires separately developed directions or separate hypotheses')
                by_direction={}
                for s in scenarios:
                    for node in leaves((s.get('conditions') or {}).get('readiness'))+leaves((s.get('conditions') or {}).get('invalidation')):
                        if node['kind']=='qualitative':by_direction.setdefault(node['id'],set()).add(s['direction'])
                if any(len(ds)>1 for ds in by_direction.values()):routing.append('opposing scenarios reuse qualitative confirmation id; use scenario-specific structural adjudication')
            if o['disposition'] not in ('developed','retained') or o['market_readiness'] in ('invalidated','expired'):raise ValueError('retired thesis cannot request preparation')
            if not scenarios:raise ValueError('preparation requires developed scenario')
            if not deps:raise ValueError('preparation requires dependency links or explicit independence claim')
            if o['preparation']=='suitable_now' and o['market_readiness']!='ready':raise ValueError('immediate preparation requires declared market readiness; use conditional')
            if conditions['readiness'] is None or conditions['invalidation'] is None or conditions['expiry'] is None:raise ValueError('preparation requires explicit readiness, invalidation, expiry conditions (qualitative allowed)')
            _text_list(o.get('c05_obligations'),'c05 obligations')
            if not any(s['references'] for s in scenarios):raise ValueError('preparation needs meaningful path reference')
        derived.append({'opportunity_id':oid,'preparation_requested':want,'blocking_evidence_and_geometry':list(dict.fromkeys(blockers)),'computed_scenarios':computed,'scenario_contracts':scenario_contracts,'execution_economics_unknown':any(s.get('friction') is None or s['friction'].get('total_sensitivity_bps') is None for s in computed),'routing_contract_blockers':list(dict.fromkeys(routing)),'production_routable':False})
    predmap={o['opportunity_id']:o.get('predecessor_id') for o in items}
    for oid,pred in predmap.items():
        seen={oid}
        while pred is not None:
            if pred in seen:raise ValueError('cyclic hypothesis evolution')
            seen.add(pred)
            if pred not in predmap and pred not in known_prior_ids:raise ValueError('unknown predecessor')
            pred=predmap.get(pred)
    if requested==0:text(obj.get('zero_preparation_rationale'),'zero preparation rationale')
    bv_raw=obj.get('book_views')
    norm_book_views=None
    if bv_raw is not None:
        if not isinstance(bv_raw,dict) or set(bv_raw.keys())!=set(BOOK_LANES):
            raise ValueError('book_views must declare both swing and tactical books explicitly')
        opp_by_id={o['opportunity_id']:o for o in items}
        norm_book_views={}
        for bk in BOOK_LANES:
            entry=bv_raw[bk]
            if not isinstance(entry,dict):
                raise ValueError(f'book_views.{bk} must be object')
            st_bk=entry.get('status')
            if st_bk not in BOOK_STATUSES:
                raise ValueError(f'book_views.{bk}.status invalid: {st_bk!r}')
            oids=entry.get('opportunity_ids')
            if oids is None: oids=[]
            if not isinstance(oids,list) or any(not isinstance(x,str) or x not in opp_by_id for x in oids):
                raise ValueError(f'book_views.{bk}.opportunity_ids must reference draft opportunities')
            if len(oids)!=len(set(oids)):
                raise ValueError(f'book_views.{bk}.opportunity_ids contains duplicate opportunity_id')
            srefs=entry.get('scenario_refs')
            if srefs is None: srefs=[]
            if not isinstance(srefs,list):
                raise ValueError(f'book_views.{bk}.scenario_refs must be list')
            seen_srefs=set()
            norm_srefs=[]
            for sr in srefs:
                if not isinstance(sr,dict):
                    raise ValueError(f'book_views.{bk}.scenario_refs entry must be object')
                oid_r=sr.get('opportunity_id'); rev_r=sr.get('revision'); sid_r=sr.get('scenario_id'); lane_r=sr.get('structural_lane')
                if oid_r not in opp_by_id:
                    raise ValueError(f'book_views.{bk}.scenario_refs unknown opportunity_id: {oid_r!r}')
                opp_r=opp_by_id[oid_r]
                if type(rev_r) is not int or rev_r!=opp_r['revision']:
                    raise ValueError(f'book_views.{bk}.scenario_refs revision mismatch for {oid_r}')
                scen_ids={sc.get('scenario_id') for sc in (opp_r.get('scenarios') or []) if isinstance(sc,dict)}
                if sid_r not in scen_ids:
                    raise ValueError(f'book_views.{bk}.scenario_refs unknown scenario_id {sid_r!r} for {oid_r}')
                if lane_r not in LANES:
                    raise ValueError(f'book_views.{bk}.scenario_refs invalid structural_lane: {lane_r!r}')
                hp_r=opp_r.get('horizon_profile')
                if isinstance(hp_r,dict):
                    if hp_r.get('book')!=bk:
                        raise ValueError(f'book_views.{bk}.scenario_refs references {oid_r} belonging to {hp_r.get("book")} book')
                    if hp_r.get('structural_lane')!=lane_r:
                        raise ValueError(f'book_views.{bk}.scenario_refs structural_lane mismatch for {oid_r}')
                key_sr=(oid_r,sid_r)
                if key_sr in seen_srefs:
                    raise ValueError(f'book_views.{bk}.scenario_refs duplicate reference {key_sr}')
                seen_srefs.add(key_sr)
                norm_srefs.append({'opportunity_id':oid_r,'revision':rev_r,'scenario_id':sid_r,'structural_lane':lane_r})
            for oid_x in oids:
                hp_x=opp_by_id[oid_x].get('horizon_profile')
                if isinstance(hp_x,dict) and hp_x.get('book')!=bk:
                    raise ValueError(f'book_views.{bk}.opportunity_ids references {oid_x} belonging to {hp_x.get("book")} book')
            if st_bk=='populated':
                if not oids and not norm_srefs:
                    raise ValueError(f'book_views.{bk} populated requires non-empty opportunity_ids or scenario_refs')
                if entry.get('empty_reason') is not None:
                    raise ValueError(f'book_views.{bk} populated must not carry empty_reason')
            elif st_bk=='empty':
                if oids or norm_srefs:
                    raise ValueError(f'book_views.{bk} empty must not contain opportunity_ids or scenario_refs')
                er=entry.get('empty_reason')
                if er not in EMPTY_BOOK_REASONS:
                    raise ValueError(f'book_views.{bk}.empty_reason invalid: {er!r}')
                text(entry.get('rationale'),f'book_views.{bk}.rationale')
            elif st_bk=='unassessed':
                if oids or norm_srefs:
                    raise ValueError(f'book_views.{bk} unassessed must not contain opportunity_ids or scenario_refs')
                if entry.get('empty_reason') is not None:
                    raise ValueError(f'book_views.{bk} unassessed must not carry empty_reason')
            norm_book_views[bk]={
                'status':st_bk,
                'opportunity_ids':list(oids),
                'scenario_refs':norm_srefs,
                'empty_reason':entry.get('empty_reason'),
                'rationale':entry.get('rationale'),
            }
        # Inverse completeness: every opportunity with horizon_profile must appear in its declared book.
        for o_item in items:
            hp_i=o_item.get('horizon_profile')
            if isinstance(hp_i,dict):
                bk_decl=hp_i.get('book')
                if bk_decl in norm_book_views:
                    bk_entry=norm_book_views[bk_decl]
                    listed_ids=set(bk_entry['opportunity_ids'])|{sr['opportunity_id'] for sr in bk_entry['scenario_refs']}
                    if o_item['opportunity_id'] not in listed_ids:
                        raise ValueError(f"opportunity {o_item['opportunity_id']} ({bk_decl}) missing from book_views.{bk_decl}")
    else:
        if require_two_book or any(isinstance(o_item.get('horizon_profile'),dict) for o_item in items) or obj.get('require_book_views') is True:
            hint = ' (required keys: swing, tactical; each with opportunity_ids/scenario_refs or empty_reason)'
            raise ValueError(('v1.3 draft must declare book_views explicitly (owner-enforced Two-Book)' if require_two_book else 'v1.3 draft with horizon_profile must declare book_views explicitly') + hint)
    res={'schema':'openbot-c04-offline-validation-v1','valid_shape':True,'require_two_book':require_two_book,'source_run_id':context['source_run_id'],'c04_run_id':obj['c04_run_id'],
            'decision_ms':decision,'requested_preparation_count':requested,'opportunities':derived,'book_views':norm_book_views,
            'production_routable':False,'status':'offline_draft_only','limitation':'No active state commit, complete host routing verification, professional acceptance or execution authorization.'}
    for _ck in ('anchor_cutoff_ms','initial_decision_ms','effective_decision_ms','clock_mode'):
        if _ck in obj and obj[_ck] is not None:
            res[_ck]=obj[_ck]
    return res


def render_report(obj, receipt):
    """Deterministic projection of researcher judgments, not a second analysis."""
    lines=['# C04 Opportunity Intelligence — OFFLINE DRAFT','',f"Source: `{obj['source_run_id']}` · cutoff `{obj['source_cutoff_ms']}` · decision `{obj['decision_ms']}`",'',
           '**Not production-routable.** No execution authorization. Evidence and reasoning acceptance remain separate.','',obj['comparison_summary'],'']
    if receipt.get('book_views'):
        lines.append('## Two-Book Summary')
        for bk in BOOK_LANES:
            bve=receipt['book_views'].get(bk) or {}
            b_ids=bve.get('opportunity_ids') or [sr['opportunity_id'] for sr in (bve.get('scenario_refs') or [])]
            detail=', '.join(b_ids) if b_ids else (bve.get('empty_reason') or 'none')
            lines.append(f"- {bk.title()} book: `{bve.get('status')}` ({detail})")
        lines.append('')
    if not receipt['requested_preparation_count']:lines.extend(['## No preparation requested',obj['zero_preparation_rationale'],''])
    for o,r in zip(obj['opportunities'],receipt['opportunities']):
        lines.extend([f"## {o['symbol']} — {o['horizon']} — {o['direction']}",f"Attention: {o['attention']} | Preparation: {o['preparation']} | Market readiness: {o['market_readiness']} | Disposition: {o['disposition']}",'',o['thesis'],'',o['development'],'',f"Comparison: {o['comparison']}",f"Timing: {o['timing']}",f"Negative knowledge: {o['negative_knowledge']}",''])
        for rival in o['rivals']:lines.append(f'- Rival: {rival}')
        for limitation in o['limitations']:lines.append(f'- Limitation: {limitation}')
        for b in r['blocking_evidence_and_geometry']:lines.append(f'- Evidence/geometry blocker: {b}')
        for b in r.get('routing_contract_blockers',[]):lines.append(f'- Routing contract blocker: {b}')
        lines.append('')
        for s in r['computed_scenarios']:
            g=s['geometry']; lines.append(f"### Scenario {s['scenario_id']}")
            if g:
                lines.append(f"Entry {g['entry_region']['low']:g}–{g['entry_region']['high']:g}; analytical invalidation {g['analytical_invalidation']:g} (not order).")
                for ref in g['references']:
                    ri=ref['gross_r']; lines.append(f"- {ref['id']} {ref['level']:g}: gross R {ri['min']:.3g}–{ri['max']:.3g}" if ri else f"- {ref['id']} {ref['level']:g}: ratio undefined")
            else:lines.append('No fixed point-risk geometry.')
            mp = s.get('multipath_economics')
            if isinstance(mp, dict) and isinstance(mp.get('paths'), dict):
                ps = mp['paths']
                be = (mp.get('breakeven_win_rate') or {}).get('vs_full_stop_continuation')
                be_s = f"{be:.3f}" if be is not None else 'n/a'
                lines.append(
                    f"- Multi-path ({mp.get('disposition')}): "
                    f"full_stop={ps['full_stop'].get('net_r')}R, "
                    f"partial_rev={ps['partial_exit_then_reversal'].get('net_r')}R, "
                    f"cont={ps['continuation_to_distant_objective'].get('net_r')}R, "
                    f"expiry={ps['expiry_or_time_decay'].get('net_r')}R; "
                    f"BE_win_rate(arith)={be_s}"
                )
        lines.append('')
    return '\n'.join(lines)+'\n'


def compact_receipt(receipt):
    """Keep blocker detail, omit duplicated numerical scenario trees from default responses."""
    out={k:v for k,v in receipt.items() if k!='opportunities'}
    out['opportunities']=[{k:v for k,v in item.items() if k!='computed_scenarios'} for item in receipt['opportunities']]
    out['receipt_view']='compact; full_receipt=true returns numerical scenario trees'
    return out
