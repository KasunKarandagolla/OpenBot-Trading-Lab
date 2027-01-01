"""Compact C03->C04 handover contract validator (`c03_handover.json`).

Supports backward-compatible versioned schemas:
- `openbot-c03-handover-v1` (historical baseline preserved unchanged)
- `openbot-c03-handover-v1.1` (final C01-C03 producer schema with symmetric `priority` and `reserve`
  structure, `conditional_direction`, multi-source `dependency_links`, `liquidity_positioning_summary`
  with explicit measured vs unknown/unacquired/unavailable/incomplete/not_applicable semantics,
  `competing_interpretations`, and `reconsideration_conditions`)

Zero forced quotas: `priority` may legitimately contain 0, 1, 12, or >15 items.
No C04 setup derivation, forced rank, or compulsory specialist calls merely to populate fields.
"""
import copy
import math
import re

HANDOVER_SCHEMA = 'openbot-c03-handover-v1'
HANDOVER_SCHEMA_V1_1 = 'openbot-c03-handover-v1.1'
SUPPORTED_HANDOVER_SCHEMAS = frozenset({HANDOVER_SCHEMA, HANDOVER_SCHEMA_V1_1})
SCOPES = frozenset({'complete', 'partial', 'targeted'})
REQUIRED_PRIORITY_FIELDS_V1 = (
    'opportunity_id', 'symbol', 'horizon', 'origin_and_stage',
    'priority_rationale', 'remaining_consequential_question', 'evidence_handles',
)
REQUIRED_PRIORITY_FIELDS = REQUIRED_PRIORITY_FIELDS_V1  # Backward-compatible export name
REQUIRED_SYMMETRIC_FIELDS_V1_1 = (
    'opportunity_id', 'symbol', 'horizon', 'thesis', 'conditional_direction',
    'origin_and_stage', 'nearby_references', 'dependency_links',
    'liquidity_positioning_summary', 'competing_interpretations',
    'remaining_consequential_question', 'evidence_handles', 'reconsideration_conditions',
)
CONDITIONAL_DIRECTIONS = frozenset({
    'long', 'short', 'two_sided', 'mean_reversion', 'neutral_compression', 'uncertain',
})
DEPENDENCY_LINK_KINDS = frozenset({'benchmark_regime', 'sector', 'cluster', 'independent'})
VALUE_STATUSES = frozenset({
    'measured', 'unknown', 'unacquired', 'unavailable', 'incomplete', 'not_applicable',
})
FUNDING_RATE_KINDS = frozenset({'settled', 'indicative_last', 'unknown'})
HANDLE_HEX_RE = re.compile(r'^[a-f0-9]{32}$')


def _is_finite_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def _check_handles(handles, label, known_handles, required=True):
    if handles is None:
        if required:
            raise ValueError(f"{label} requires non-empty evidence_handles")
        return
    if not isinstance(handles, list) or any(not isinstance(h, str) or not h.strip() for h in handles):
        raise ValueError(f"{label} evidence_handles must be a list of non-empty strings")
    if required and not handles:
        raise ValueError(f"{label} requires non-empty evidence_handles")
    if known_handles is not None:
        missing = [h for h in handles if h not in known_handles]
        if missing:
            raise ValueError(f"{label} cites unknown handles: {missing}")


def _validate_sub_handle(sub, label, known_handles, item_handles):
    eh = sub.get('evidence_handle')
    if eh is not None:
        if not isinstance(eh, str) or not eh.strip():
            raise ValueError(f"{label} evidence_handle must be a non-empty string")
        if known_handles is not None and eh not in known_handles:
            raise ValueError(f"{label} cites unknown evidence_handle '{eh}'")
    elif not item_handles:
        raise ValueError(f"{label} measured value requires evidence_handle or item evidence_handles")


def _validate_liquidity_positioning_summary(summary, label, known_handles, item_handles):
    if not isinstance(summary, dict):
        raise ValueError(f"{label} liquidity_positioning_summary must be an object")
    required_keys = ('qv24h_usd', 'oi_notional', 'funding', 'slippage')
    for rk in required_keys:
        if rk not in summary or not isinstance(summary[rk], dict):
            raise ValueError(f"{label} liquidity_positioning_summary requires object '{rk}'")

    # 1. qv24h_usd
    qv = summary['qv24h_usd']
    qst = qv.get('status')
    if qst not in VALUE_STATUSES:
        raise ValueError(f"{label} qv24h_usd invalid status: {qst!r}")
    if qst == 'measured':
        if not _is_finite_num(qv.get('value')) or float(qv['value']) < 0:
            raise ValueError(f"{label} measured qv24h_usd requires finite non-negative 'value'")
        unit = qv.get('unit', 'USD')
        if not isinstance(unit, str) or not unit.strip():
            raise ValueError(f"{label} measured qv24h_usd requires unit string")
        _validate_sub_handle(qv, f"{label}.qv24h_usd", known_handles, item_handles)
    else:
        if qv.get('value') is not None:
            raise ValueError(f"{label} non-measured qv24h_usd (status={qst!r}) must have value=null (no false zeros)")

    # 2. oi_notional (+ optional oi_quantity)
    oi = summary['oi_notional']
    ost = oi.get('status')
    if ost not in VALUE_STATUSES:
        raise ValueError(f"{label} oi_notional invalid status: {ost!r}")
    if ost == 'measured':
        if not _is_finite_num(oi.get('value')) or float(oi['value']) < 0:
            raise ValueError(f"{label} measured oi_notional requires finite non-negative 'value'")
        if not isinstance(oi.get('unit'), str) or not oi['unit'].strip():
            raise ValueError(f"{label} measured oi_notional requires explicit 'unit' (e.g. 'USD')")
        if not isinstance(oi.get('scope'), str) or not oi['scope'].strip():
            raise ValueError(f"{label} measured oi_notional requires explicit 'scope' (e.g. 'binance_usdm_futures')")
        _validate_sub_handle(oi, f"{label}.oi_notional", known_handles, item_handles)
    else:
        if oi.get('value') is not None:
            raise ValueError(f"{label} non-measured oi_notional (status={ost!r}) must have value=null (no false zeros)")

    if 'oi_quantity' in summary and summary['oi_quantity'] is not None:
        oiq = summary['oi_quantity']
        if not isinstance(oiq, dict) or oiq.get('status') not in VALUE_STATUSES:
            raise ValueError(f"{label} oi_quantity invalid status")
        if oiq['status'] == 'measured':
            if not _is_finite_num(oiq.get('value')) or float(oiq['value']) < 0 or not isinstance(oiq.get('unit'), str) or not oiq['unit'].strip():
                raise ValueError(f"{label} measured oi_quantity requires finite non-negative value and base unit")
            _validate_sub_handle(oiq, f"{label}.oi_quantity", known_handles, item_handles)
        elif oiq.get('value') is not None:
            raise ValueError(f"{label} non-measured oi_quantity must have value=null")

    # 3. funding
    fu = summary['funding']
    fst = fu.get('status')
    if fst not in VALUE_STATUSES:
        raise ValueError(f"{label} funding invalid status: {fst!r}")
    if fst == 'measured':
        if not _is_finite_num(fu.get('rate_pct')):
            raise ValueError(f"{label} measured funding requires finite 'rate_pct'")
        if not _is_finite_num(fu.get('cadence_hours')) or float(fu['cadence_hours']) <= 0:
            raise ValueError(f"{label} measured funding requires positive 'cadence_hours'")
        rkind = fu.get('rate_kind', 'unknown')
        if rkind not in FUNDING_RATE_KINDS:
            raise ValueError(f"{label} funding invalid rate_kind: {rkind!r}")
        _validate_sub_handle(fu, f"{label}.funding", known_handles, item_handles)
    else:
        if fu.get('rate_pct') is not None:
            raise ValueError(f"{label} non-measured funding (status={fst!r}) must have rate_pct=null")

    # 4. slippage (explicit notional size required when measured; never guessed)
    sl = summary['slippage']
    sst = sl.get('status')
    if sst not in VALUE_STATUSES:
        raise ValueError(f"{label} slippage invalid status: {sst!r}")
    if sst == 'measured':
        if not _is_finite_num(sl.get('notional_usd')) or float(sl['notional_usd']) <= 0:
            raise ValueError(f"{label} measured slippage requires positive 'notional_usd'")
        has_side = False
        for sk in ('buy_bps', 'sell_bps'):
            if sl.get(sk) is not None:
                if not _is_finite_num(sl[sk]) or float(sl[sk]) < 0:
                    raise ValueError(f"{label} measured slippage '{sk}' must be finite >= 0")
                has_side = True
        if not has_side:
            raise ValueError(f"{label} measured slippage requires buy_bps and/or sell_bps")
        _validate_sub_handle(sl, f"{label}.slippage", known_handles, item_handles)
    else:
        if any(sl.get(sk) is not None for sk in ('buy_bps', 'sell_bps')):
            raise ValueError(f"{label} non-measured slippage (status={sst!r}) must not supply guessed buy_bps/sell_bps")


def _validate_v1_1_item(item, tier, seen_opps, cluster_ids, known_handles, known_symbols):
    if not isinstance(item, dict):
        raise ValueError(f'{tier} items must be objects')
    for f in REQUIRED_SYMMETRIC_FIELDS_V1_1:
        if f not in item:
            raise ValueError(f"{tier} item missing required v1.1 field '{f}'")
    if tier == 'priority' and not str(item.get('priority_rationale', '')).strip():
        raise ValueError(f"priority item '{item.get('opportunity_id')}' requires non-empty priority_rationale")
    if tier == 'reserve' and not str(item.get('reserve_rationale') or item.get('reason') or item.get('rationale') or '').strip():
        raise ValueError(f"reserve item '{item.get('opportunity_id')}' requires non-empty reserve_rationale (or reason/rationale)")

    oid = item['opportunity_id']
    if not isinstance(oid, str) or not oid.strip():
        raise ValueError(f'{tier} item requires non-empty string opportunity_id')
    if oid in seen_opps:
        raise ValueError(f"duplicate opportunity_id '{oid}'")
    seen_opps.add(oid)
    label = f"{tier} item '{oid}'"

    for sf in ('symbol', 'horizon', 'thesis', 'origin_and_stage', 'remaining_consequential_question'):
        if not isinstance(item.get(sf), str) or not item[sf].strip():
            raise ValueError(f"{label} requires non-empty string '{sf}'")
    if known_symbols is not None and item['symbol'] not in known_symbols:
        raise ValueError(f"{label} references unknown symbol '{item['symbol']}'")

    if item['conditional_direction'] not in CONDITIONAL_DIRECTIONS:
        raise ValueError(f"{label} invalid conditional_direction: {item['conditional_direction']!r}; expected {sorted(CONDITIONAL_DIRECTIONS)}")

    _check_handles(item.get('evidence_handles'), label, known_handles, required=True)
    # v1.3 evidence-qualified dossier transfer: declared dossiers must be known and also listed as evidence.
    if item.get('dossier_handles') is not None:
        _check_handles(item.get('dossier_handles'), label + ' dossier_handles', known_handles, required=False)
        if len(item['dossier_handles']) != len(set(item['dossier_handles'])):
            raise ValueError(f"{label} dossier_handles must be unique")
        if not set(item['dossier_handles']) <= set(item.get('evidence_handles') or []):
            raise ValueError(f"{label} dossier_handles must also appear in evidence_handles")
    for cid in item.get('cluster_ids') or []:
        if cid not in cluster_ids:
            raise ValueError(f"{label} references unknown cluster_id '{cid}'")

    # Nearby causal references (symmetric on priority and reserve)
    refs = item.get('nearby_references')
    if not isinstance(refs, list):
        raise ValueError(f"{label} nearby_references must be a list")
    for ref in refs:
        if not isinstance(ref, dict) or not all(k in ref for k in ('lane', 'pivot_type', 'price', 'relation')):
            raise ValueError(f"nearby_reference on '{oid}' missing lane/pivot_type/price/relation")
        if not _is_finite_num(ref.get('price')):
            raise ValueError(f"nearby_reference on '{oid}' requires finite numeric price")
        if ref.get('signed_distance_atr') is not None and not _is_finite_num(ref.get('signed_distance_atr')):
            raise ValueError(f"nearby_reference on '{oid}' signed_distance_atr must be finite numeric or null")
        if ref.get('handle_id') is not None:
            if not isinstance(ref['handle_id'], str) or not ref['handle_id'].strip():
                raise ValueError(f"nearby_reference on '{oid}' handle_id must be non-empty string")
            if known_handles is not None and ref['handle_id'] not in known_handles:
                raise ValueError(f"nearby_reference on '{oid}' cites unknown handle '{ref['handle_id']}'")

    # Multiple benchmark / sector / cluster / independent dependency links
    dlinks = item.get('dependency_links')
    if not isinstance(dlinks, list) or not dlinks:
        raise ValueError(f"{label} dependency_links must be a non-empty list")
    for dl in dlinks:
        if not isinstance(dl, dict) or dl.get('kind') not in DEPENDENCY_LINK_KINDS or not isinstance(dl.get('ref'), str) or not dl['ref'].strip():
            raise ValueError(f"{label} dependency_link requires valid kind {sorted(DEPENDENCY_LINK_KINDS)} and non-empty ref")
        if dl['kind'] == 'cluster' and dl['ref'] not in cluster_ids:
            raise ValueError(f"{label} dependency_link references unknown cluster '{dl['ref']}'")

    # Compact liquidity & positioning summary with explicit status/units & lineage
    _validate_liquidity_positioning_summary(item['liquidity_positioning_summary'], label, known_handles, item['evidence_handles'])

    # Competing interpretations & reconsideration conditions
    comp = item.get('competing_interpretations')
    if not isinstance(comp, list) or not comp:
        raise ValueError(f"{label} competing_interpretations must be a non-empty list")
    for ci in comp:
        if isinstance(ci, str):
            if not ci.strip():
                raise ValueError(f"{label} competing_interpretations contains empty string")
        elif isinstance(ci, dict):
            if not isinstance(ci.get('interpretation'), str) or not ci['interpretation'].strip():
                raise ValueError(f"{label} competing_interpretations object requires non-empty 'interpretation'")
        else:
            raise ValueError(f"{label} competing_interpretations items must be strings or objects")

    recond = item.get('reconsideration_conditions')
    if not isinstance(recond, list) or not recond or any(not isinstance(rc, str) or not rc.strip() for rc in recond):
        raise ValueError(f"{label} reconsideration_conditions must be a non-empty list of non-empty strings")


def normalize_handover_for_consumer(obj):
    """Return a v1.1-normalized view of a validated v1 or v1.1 handover without fabricating data.

    Preserves `source_schema` and fills absent v1 fields explicitly with `unacquired`/`uncertain`.
    """
    schema = obj.get('schema')
    if schema not in SUPPORTED_HANDOVER_SCHEMAS:
        raise ValueError(f"unsupported handover schema: {schema!r}")
    out = copy.deepcopy(obj)
    out['source_schema'] = schema
    if schema == HANDOVER_SCHEMA_V1_1:
        return out

    def _empty_liq():
        return {
            'qv24h_usd': {'value': None, 'status': 'unacquired'},
            'oi_notional': {'value': None, 'status': 'unacquired'},
            'funding': {'rate_pct': None, 'cadence_hours': None, 'status': 'unacquired'},
            'slippage': {'notional_usd': None, 'buy_bps': None, 'sell_bps': None, 'status': 'unacquired'},
        }

    out['schema'] = HANDOVER_SCHEMA_V1_1
    for tier in ('priority', 'reserve'):
        norm_items = []
        for idx, item in enumerate(out.get(tier) or []):
            ni = dict(item)
            ni.setdefault('opportunity_id', f"{ni.get('symbol', 'unknown')}:{ni.get('horizon', 'unspecified')}:{tier}_{idx}")
            ni.setdefault('horizon', 'unspecified')
            ni.setdefault('thesis', ni.get('priority_rationale') or ni.get('reason') or ni.get('rationale') or ni.get('origin_and_stage') or 'migrated_v1_item')
            ni.setdefault('conditional_direction', 'uncertain')
            ni.setdefault('origin_and_stage', 'unspecified_in_v1')
            ni.setdefault('nearby_references', [])
            if 'dependency_links' not in ni:
                cids = ni.get('cluster_ids') or []
                ni['dependency_links'] = [{'kind': 'cluster', 'ref': c} for c in cids] or [{'kind': 'independent', 'ref': 'unspecified_in_v1'}]
            ni.setdefault('liquidity_positioning_summary', _empty_liq())
            ni.setdefault('competing_interpretations', ['not_separately_structured_in_v1'])
            ni.setdefault('remaining_consequential_question', ni.get('reason') or ni.get('rationale') or 'not_separately_structured_in_v1')
            ni.setdefault('reconsideration_conditions', ['migrated_from_v1_review_required'])
            if tier == 'reserve' and 'reserve_rationale' not in ni:
                ni['reserve_rationale'] = ni.get('reason') or ni.get('rationale') or ''
            norm_items.append(ni)
        out[tier] = norm_items
    return out


def validate_handover(
    obj,
    known_handles=None,
    *,
    expected_run_id=None,
    expected_cutoff_ms=None,
    expected_eligible_coin=None,
    known_symbols=None,
):
    """Validate c03_handover.json (v1 or v1.1) structure, denominators, run identity, and full lineage."""
    if not isinstance(obj, dict):
        raise ValueError('handover must be a JSON object')
    schema = obj.get('schema')
    if schema not in SUPPORTED_HANDOVER_SCHEMAS:
        raise ValueError(f'invalid handover schema: expected one of {sorted(SUPPORTED_HANDOVER_SCHEMAS)}, got {schema!r}')
    is_v1_1 = (schema == HANDOVER_SCHEMA_V1_1)

    if not isinstance(obj.get('run_id'), str) or not obj['run_id'].strip():
        raise ValueError('handover requires non-empty run_id')
    if expected_run_id is not None and obj['run_id'] != expected_run_id:
        raise ValueError(f"handover run_id mismatch: got '{obj['run_id']}', expected '{expected_run_id}'")
    if type(obj.get('cutoff_ms')) is not int or obj['cutoff_ms'] < 0:
        raise ValueError('handover requires integer cutoff_ms >= 0')
    if expected_cutoff_ms is not None and obj['cutoff_ms'] != expected_cutoff_ms:
        raise ValueError(f"handover cutoff_ms mismatch: got {obj['cutoff_ms']}, expected {expected_cutoff_ms}")
    if obj.get('scope') not in SCOPES:
        raise ValueError(f"invalid handover scope: {obj.get('scope')}")

    den = obj.get('universe_denominators')
    if not isinstance(den, dict) or not all(type(den.get(k)) is int and den[k] >= 0 for k in ('eligible_coin', 'evaluated_native')):
        raise ValueError('handover requires integer universe_denominators (eligible_coin, evaluated_native)')
    elig = den['eligible_coin']
    ev_nat = den['evaluated_native']
    if expected_eligible_coin is not None and elig != expected_eligible_coin:
        raise ValueError(f"eligible_coin denominator mismatch: got {elig}, expected {expected_eligible_coin}")
    if ev_nat > elig:
        raise ValueError(f"evaluated_native ({ev_nat}) exceeds eligible_coin ({elig})")
    if 'rwa_tagged' in den:
        if type(den['rwa_tagged']) is not int or den['rwa_tagged'] < 0 or den['rwa_tagged'] > elig:
            raise ValueError(f"invalid rwa_tagged denominator: {den['rwa_tagged']} (eligible_coin={elig})")
    if 'index_excluded' in den and (type(den['index_excluded']) is not int or den['index_excluded'] < 0):
        raise ValueError(f"invalid index_excluded denominator: {den['index_excluded']}")
    if 'requested' in den:
        if type(den['requested']) is not int or den['requested'] < 0 or ev_nat > den['requested']:
            raise ValueError(f"evaluated_native ({ev_nat}) exceeds requested ({den.get('requested')})")

    if obj['scope'] == 'targeted' and not str(obj.get('scoped_coverage_note', '')).strip():
        raise ValueError('targeted handover must declare scoped_coverage_note')

    # Dependency clusters
    clusters = obj.get('dependency_clusters')
    if not isinstance(clusters, list):
        raise ValueError('dependency_clusters must be a list')
    cluster_ids = set()
    for cl in clusters:
        if not isinstance(cl, dict) or not isinstance(cl.get('id'), str) or not cl['id'].strip():
            raise ValueError('each dependency_cluster requires a non-empty string id')
        if cl['id'] in cluster_ids:
            raise ValueError(f"duplicate dependency_cluster id: '{cl['id']}'")
        cluster_ids.add(cl['id'])
        members = cl.get('members', [])
        if not isinstance(members, list) or any(not isinstance(m, str) for m in members):
            raise ValueError(f"dependency_cluster '{cl['id']}' members must be strings")
        if known_symbols is not None:
            bad = [m for m in members if m not in known_symbols]
            if bad:
                raise ValueError(f"dependency_cluster '{cl['id']}' references unknown symbols: {bad}")

    for tier in ('priority', 'reserve', 'controls'):
        if not isinstance(obj.get(tier), list):
            raise ValueError(f'handover {tier} must be a list')

    c02_context = obj.get('c02_context')
    lens_ids = set()
    if c02_context is not None:
        if (not isinstance(c02_context, dict) or not isinstance(c02_context.get('lenses'), dict) or
                not re.fullmatch('[a-f0-9]{64}', str(c02_context.get('source_sha256', '')))):
            raise ValueError('c02_context requires the sealed anticipation hash and a lens map')
        lens_ids = set(c02_context['lenses'])
    for item in (*obj['priority'], *obj['reserve']):
        if isinstance(item, dict) and 'source_lens_ids' in item:
            ids = item['source_lens_ids']
            if (not isinstance(ids, list) or any(not isinstance(lid, str) or lid not in lens_ids for lid in ids)
                    or len(ids) != len(set(ids))):
                raise ValueError('source_lens_ids must be unique keys in the sealed C02 context')

    seen_opps = set()
    if is_v1_1:
        for tier in ('priority', 'reserve'):
            for item in obj[tier]:
                _validate_v1_1_item(item, tier, seen_opps, cluster_ids, known_handles, known_symbols)
        control_tiers = ('controls',)
    else:
        # Legacy v1 validation preserved unchanged
        for item in obj['priority']:
            if not isinstance(item, dict):
                raise ValueError('priority items must be objects')
            for f in REQUIRED_PRIORITY_FIELDS_V1:
                if f not in item:
                    raise ValueError(f"priority item missing required field '{f}'")
            oid = item['opportunity_id']
            if oid in seen_opps:
                raise ValueError(f"duplicate opportunity_id '{oid}'")
            seen_opps.add(oid)
            if known_symbols is not None and item['symbol'] not in known_symbols:
                raise ValueError(f"priority item '{oid}' references unknown symbol '{item['symbol']}'")
            _check_handles(item.get('evidence_handles'), f"priority item '{oid}'", known_handles, required=True)
            for cid in item.get('cluster_ids') or []:
                if cid not in cluster_ids:
                    raise ValueError(f"priority item '{oid}' references unknown cluster_id '{cid}'")
            for ref in item.get('nearby_references', []):
                if not isinstance(ref, dict) or not all(k in ref for k in ('lane', 'pivot_type', 'price', 'relation')):
                    raise ValueError(f"nearby_reference on '{oid}' missing lane/pivot_type/price/relation")
        control_tiers = ('reserve', 'controls')

    for tier in control_tiers:
        for i, item in enumerate(obj[tier]):
            if not isinstance(item, dict):
                raise ValueError(f"{tier}[{i}] must be an object")
            label = item.get('opportunity_id') or item.get('symbol') or f"{tier}[{i}]"
            if not (item.get('symbol') or item.get('opportunity_id')):
                raise ValueError(f"{tier}[{i}] requires symbol or opportunity_id")
            if known_symbols is not None and item.get('symbol') and item['symbol'] not in known_symbols:
                raise ValueError(f"{tier} item '{label}' references unknown symbol '{item['symbol']}'")
            if not str(item.get('reason') or item.get('rationale') or '').strip():
                raise ValueError(f"{tier} item '{label}' requires reason or rationale")
            _check_handles(item.get('evidence_handles'), f"{tier} item '{label}'", known_handles, required=True)
            for cid in item.get('cluster_ids') or []:
                if cid not in cluster_ids:
                    raise ValueError(f"{tier} item '{label}' references unknown cluster_id '{cid}'")

    # Wider evidence index lineage check
    wider = obj.get('wider_evidence_index')
    if not isinstance(wider, dict) or not wider:
        raise ValueError('wider_evidence_index must be a non-empty dict')
    if known_handles is not None:
        for wk, wv in wider.items():
            if isinstance(wv, str) and HANDLE_HEX_RE.fullmatch(wv):
                if wv not in known_handles:
                    raise ValueError(f"wider_evidence_index['{wk}'] cites unknown handle '{wv}'")
            elif isinstance(wv, list):
                for entry in wv:
                    if isinstance(entry, str) and HANDLE_HEX_RE.fullmatch(entry) and entry not in known_handles:
                        raise ValueError(f"wider_evidence_index['{wk}'] cites unknown handle '{entry}'")

    return {
        'valid': True,
        'schema': schema,
        'run_id': obj['run_id'],
        'cutoff_ms': obj['cutoff_ms'],
        'scope': obj['scope'],
        'counts': {
            'priority': len(obj['priority']),
            'reserve': len(obj['reserve']),
            'controls': len(obj['controls']),
            'dependency_clusters': len(clusters),
        },
    }


def render_c03_research_md(handover, *, lens_dispositions=None, cards=None):
    """Deterministic JSON -> Markdown renderer for C03 research (Blueprint §4.3/WP4).
    Preserves the agent's recorded thesis, rationale, rivals, dispositions, and exact literals
    (including '$100k') without fabricating analysis.
    """
    lines = [
        '# C03 Opportunity Research',
        '',
        f"Run: `{handover.get('run_id')}` · Cutoff: `{handover.get('cutoff_ms')}` · Scope: `{handover.get('scope')}`",
        '',
    ]
    if lens_dispositions:
        lines.append('## C02 Lens Dispositions')
        for d in lens_dispositions:
            ref = f" (ref: {d.get('referenced_investigation')})" if d.get('referenced_investigation') else ''
            lines.append(f"- `{d.get('lens_id')}`: **{d.get('disposition')}**{ref} — {d.get('note') or ''}".rstrip(' —'))
        lines.append('')
    for tier_label, tier_key in (('Priority Candidates', 'priority'), ('Reserve Candidates', 'reserve')):
        items = handover.get(tier_key) or []
        if not items:
            continue
        lines.append(f'## {tier_label}')
        for it in items:
            sym = it.get('symbol')
            hor = it.get('horizon')
            cd = it.get('conditional_direction')
            lines.append(f"### {sym} ({hor}, {cd})")
            lines.append(f"- Thesis: {it.get('thesis')}")
            rat = it.get('priority_rationale') or it.get('reserve_rationale') or ''
            if rat:
                lines.append(f"- Rationale: {rat}")
            liq = it.get('liquidity_positioning_summary') or {}
            sl = liq.get('slippage') if isinstance(liq, dict) else None
            if isinstance(sl, dict) and sl.get('status') == 'measured':
                notional = sl.get('notional_usd')
                notional_str = f"${int(notional/1000)}k" if isinstance(notional, (int, float)) and notional >= 1000 and notional % 1000 == 0 else f"${notional}"
                lines.append(f"- Measured slippage ({notional_str}): buy {sl.get('buy_bps')} bps / sell {sl.get('sell_bps')} bps")
            if it.get('origin_and_stage'):
                lines.append(f"- Origin & stage: {it.get('origin_and_stage')}")
            if it.get('nearby_references'):
                refs = it.get('nearby_references')
                ref_txt = '; '.join(str(x) for x in refs) if isinstance(refs, list) else str(refs)
                lines.append(f"- Nearby references: {ref_txt}")
            if isinstance(liq, dict):
                pos_s = liq.get('positioning') or liq.get('funding')
                if pos_s:
                    lines.append(f"- Positioning summary: {pos_s}")
            if it.get('dependency_links'):
                deps = it.get('dependency_links')
                dep_txt = '; '.join(str(x) for x in deps) if isinstance(deps, list) else str(deps)
                lines.append(f"- Dependency links: {dep_txt}")
            if it.get('controls'):
                lines.append(f"- Controls: {it.get('controls')}")
            if it.get('reconsideration_conditions'):
                rc = it.get('reconsideration_conditions')
                rc_txt = '; '.join(str(x) for x in rc) if isinstance(rc, list) else str(rc)
                lines.append(f"- Reconsideration conditions: {rc_txt}")
            for ci in (it.get('competing_interpretations') or []):
                lines.append(f"- Competing interpretation: {ci}")
            lines.append('')
    if cards:
        lines.append('## Microstructure Cards (Sparse Projections)')
        for c in cards:
            ic = c.get('identity_clocks') or {}
            lines.append(f"- `{ic.get('candidate_id')}` ({ic.get('symbol')} {ic.get('lane')}): handles={len(c.get('supporting_handles') or [])}, unresolved={len(c.get('unresolved_questions') or [])}")
        lines.append('')
    return '\n'.join(lines) + '\n'
