"""Compact per-candidate C03 dossiers, advisory freshness, and lightweight pre-publication reassessment."""
from __future__ import annotations

import comp01_core as core
import c03_math as cm
from analytical_microstructure import (
    anchored_session_vwap,
    approximate_volume_profile,
    candle_taker_delta_proxy,
)


LANE_DEFAULT_FRESHNESS_MS = {
    '15m': 10 * 60 * 1000,
    '1h': 20 * 60 * 1000,
    '4h': 45 * 60 * 1000,
    '1d': 120 * 60 * 1000,
}


def assess_handoff_freshness(
    cutoff_ms: int,
    decision_ms: int,
    *,
    lane: str = '4h',
    advisory_budget_ms: int | None = None,
) -> dict:
    """Compute advisory freshness telemetry between evidence cutoff and C04 decision clock."""
    if type(cutoff_ms) is not int or type(decision_ms) is not int:
        raise ValueError('cutoff_ms and decision_ms must be integers')
    if decision_ms < cutoff_ms:
        raise ValueError('decision_ms cannot precede cutoff_ms')
    if lane not in core.IV_MS:
        raise ValueError(f'unsupported lane: {lane}')

    elapsed_ms = decision_ms - cutoff_ms
    budget = int(advisory_budget_ms) if advisory_budget_ms is not None else LANE_DEFAULT_FRESHNESS_MS[lane]
    lane_ms = core.IV_MS[lane]
    bars_elapsed = round(elapsed_ms / lane_ms, 4)

    if elapsed_ms <= budget:
        status = 'fresh'
    elif elapsed_ms <= 2 * budget:
        status = 'aging'
    elif lane in ('15m', '1h'):
        status = 'stale_for_tactical'
    else:
        status = 'stale'

    return {
        'schema': 'openbot-handoff-freshness-v1',
        'lane': lane,
        'cutoff_ms': cutoff_ms,
        'decision_ms': decision_ms,
        'elapsed_ms': elapsed_ms,
        'elapsed_minutes': round(elapsed_ms / 60_000.0, 2),
        'advisory_budget_minutes': round(budget / 60_000.0, 2),
        'estimated_bars_elapsed': bars_elapsed,
        'freshness_status': status,
        'advisory_only': True,
        'note': 'Advisory freshness telemetry only; C04 adjudicates whether structural validity or entry proximity decayed.',
    }


def evaluate_pre_publication_reassessment(
    *,
    cutoff_ms: int,
    decision_ms: int,
    reassessment_ms: int,
    lane: str = '1h',
    direction: str | None = None,
    invalidation_level: float | None = None,
    observation_type: str = 'closed_bar',
    latest_observation: dict | None = None,
    post_cutoff_bars: list[dict] | None = None,
    evidence_source: str | None = None,
    evidence_snapshot_sha256: str | None = None,
) -> dict:
    """Evidence-bound, path-dependent pre-publication decay/invalidation check (Finding 07).

    Strictly validates observation clocks (`cutoff_ms < observed_ms <= reassessment_ms`),
    rejects non-finite prices (`NaN`/`inf`), and checks full `post_cutoff_bars` history
    so an intermediate invalidation followed by a later recovery is never misclassified
    as intact. Preserves the distinction between `closed_bar` (close) and `live_snapshot`
    (low/high/price) invalidation semantics.
    """
    import math
    freshness = assess_handoff_freshness(cutoff_ms, reassessment_ms, lane=lane)
    invalidation_breached = None
    breach_ms = None
    breach_price = None
    obs_status = 'not_supplied'
    obs_price = None
    obs_ms = None
    bars_checked = 0

    def _finite(val):
        return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))

    def _breaches(val):
        if invalidation_level is None or not _finite(invalidation_level) or direction not in ('long', 'short'):
            return None
        if direction == 'long':
            return float(val) <= float(invalidation_level)
        return float(val) >= float(invalidation_level)

    # 1. Path-dependent post-cutoff closed-bar history check (takes precedence over point snapshot)
    if isinstance(post_cutoff_bars, list) and post_cutoff_bars:
        valid_bars = []
        seen_ct = set()
        for b in sorted((b for b in post_cutoff_bars if isinstance(b, dict)), key=lambda x: x.get('ct') if type(x.get('ct')) is int else -1):
            if not isinstance(b, dict):
                continue
            ct = b.get('ct')
            if type(ct) is not int or not (cutoff_ms < ct <= reassessment_ms):
                continue
            if ct in seen_ct:
                obs_status = 'invalid_or_nonfinite_observation'
                valid_bars = []
                break
            seen_ct.add(ct)
            px = b.get('c') if observation_type == 'closed_bar' else (b.get('l') if direction == 'long' else b.get('h'))
            if not _finite(px):
                obs_status = 'invalid_or_nonfinite_observation'
                valid_bars = []
                break
            valid_bars.append((ct, float(px)))
        if valid_bars:
            obs_status = 'evaluated'
            bars_checked = len(valid_bars)
            obs_ms, obs_price = valid_bars[-1]
            invalidation_breached = False
            for ct, px in valid_bars:
                if _breaches(px) is True:
                    invalidation_breached = True
                    breach_ms = ct
                    breach_price = px
                    break
        elif obs_status == 'not_supplied':
            obs_status = 'invalid_or_stale_observation'

    # 2. Point observation check (strictly post-cutoff, <= reassessment_ms, finite price)
    elif isinstance(latest_observation, dict):
        if latest_observation.get('eligible') is not True:
            obs_status = 'ineligible'
        else:
            raw_px = latest_observation.get('price')
            raw_ms = latest_observation.get('observed_ms')
            if type(raw_ms) is int and (cutoff_ms < raw_ms <= reassessment_ms) and _finite(raw_px):
                obs_status = 'evaluated'
                obs_ms = raw_ms
                obs_price = float(raw_px)
                invalidation_breached = _breaches(obs_price)
                if invalidation_breached is True:
                    breach_ms = obs_ms
                    breach_price = obs_price
            else:
                obs_status = 'invalid_or_stale_observation'

    if invalidation_breached is True:
        verdict = 'invalidated_during_analysis'
    elif obs_status == 'evaluated':
        verdict = 'intact_at_reassessment'
    else:
        verdict = 'unverified_since_cutoff'

    return {
        'schema': 'openbot-pre-publication-reassessment-v1',
        'cutoff_ms': cutoff_ms,
        'decision_ms': decision_ms,
        'reassessment_ms': reassessment_ms,
        'lane': lane,
        'observation_type': observation_type,
        'freshness': freshness,
        'observation_status': obs_status,
        'bars_checked': bars_checked,
        'observed_ms': obs_ms,
        'observed_price': obs_price,
        'invalidation_level': invalidation_level,
        'invalidation_breached': invalidation_breached,
        'breach_ms': breach_ms,
        'breach_price': breach_price,
        'reassessment_verdict': verdict,
        'evidence_source': evidence_source,
        'evidence_snapshot_sha256': evidence_snapshot_sha256,
        'advisory_only': True,
    }


DOSSIER_SCHEMA = 'openbot-c03-candidate-dossier-v1'
PACKET_SCHEMA = 'openbot-c04-candidate-packet-v1'


def _compact_row_metrics(row, max_keys=16):
    """Extract bounded scalar/small-dict metrics from a matching artifact row."""
    out = {}
    if not isinstance(row, dict):
        return out
    preferred = (
        'status', 'depth_status', 'lane', 'period', 'last_close_ms', 'observed_ms',
        'poc', 'vah', 'val', 'vwap', 'vwap_price_display', 'delta_fraction',
        'oi_latest', 'oi_change_pct', 'funding_rate', 'cadence_hours',
        'slippage', 'slippage_by_notional', 'measurements', 'executionEstimate',
        'coverage_status', 'quality', 'tick_reconciled', 'after_anchor',
    )
    for k in preferred:
        if k not in row:
            continue
        v = row[k]
        if isinstance(v, (int, float, bool, str)) or v is None:
            out[k] = v
        elif isinstance(v, list) and len(v) <= 4 and all(isinstance(x, (int, float, bool, str)) or x is None for x in v):
            out[k] = v
        elif isinstance(v, dict) and len(v) <= 12:
            # Keep shallow scalars/short dicts only (no raw ladders/arrays).
            sub = {}
            for sk, sv in v.items():
                if isinstance(sv, (int, float, bool, str)) or sv is None:
                    sub[sk] = sv
                elif isinstance(sv, dict) and len(sv) <= 8:
                    inner = {ik: iv for ik, iv in sv.items() if isinstance(iv, (int, float, bool, str)) or iv is None}
                    if inner:
                        sub[sk] = inner
            if sub:
                out[k] = sub
        if len(out) >= max_keys:
            break
    return out


def handover_candidate_packet(item, tier, cutoff_ms, *, reader=None):
    """Compact per-candidate packet synthesized from a validated handover item.

    When `reader` is supplied, extracts compact evidence-qualified measurements
    from eligible declared `evidence_handles` matching the candidate symbol
    so C04 starts with real quantitative context rather than narrative alone.
    Keeps `qualified=False` because this packet is still not a full
    openbot-c03-candidate-dossier-v1 artifact.
    """
    if not isinstance(item, dict):
        raise ValueError('handover item must be an object')
    sym = item.get('symbol')
    ev_handles = list(item.get('evidence_handles') or ())
    qualified_measurements = []
    measurement_handles = []
    ineligible_handles = []
    if reader is not None:
        for h in ev_handles:
            try:
                insp = reader.inspect(h)
            except Exception:
                ineligible_handles.append({'handle': h, 'reason': 'inspect_error'})
                continue
            if not insp.get('eligible'):
                ineligible_handles.append({'handle': h, 'reason': insp.get('reason') or insp.get('status') or 'ineligible'})
                continue
            try:
                art = reader.artifact(h)
            except Exception as exc:
                ineligible_handles.append({'handle': h, 'reason': f'load_error:{type(exc).__name__}'})
                continue
            prov = art.get('provenance') or {}
            rows = art.get('rows') or []
            matched = [r for r in rows if isinstance(r, dict) and r.get('symbol') == sym]
            if not matched and not rows and art.get('symbol') == sym:
                matched = [art]
            if not matched:
                continue
            compact_rows = [_compact_row_metrics(r) for r in matched[:2]]
            compact_rows = [cr for cr in compact_rows if cr]
            if not compact_rows:
                continue
            measurement_handles.append(h)
            qualified_measurements.append({
                'handle': h,
                'tool': prov.get('tool'),
                'lane': prov.get('lane') or (prov.get('arguments') or {}).get('lane'),
                'symbol': sym,
                'cutoff_ms': prov.get('cutoff_ms'),
                'available_ms': insp.get('available_ms') or prov.get('available_ms') or prov.get('retrieved_ms'),
                'metrics': compact_rows[0] if len(compact_rows) == 1 else compact_rows,
            })
    has_meas = bool(qualified_measurements)
    return {
        'schema': PACKET_SCHEMA,
        'packet_kind': ('evidence_backed_handover_packet' if has_meas else 'handover_packet_narrative_only'),
        'opportunity_id': item.get('opportunity_id'),
        'symbol': sym,
        'horizon': item.get('horizon'),
        'inherited_tier': tier,
        'conditional_direction': item.get('conditional_direction'),
        'thesis': item.get('thesis'),
        'origin_and_stage': item.get('origin_and_stage'),
        'cross_tf_references': list(item.get('nearby_references') or ()),
        'liquidity_positioning_summary': item.get('liquidity_positioning_summary') or {},
        'qualified_measurements': qualified_measurements,
        'qualified_measurement_count': len(qualified_measurements),
        'measurement_handles': measurement_handles,
        'ineligible_handles': ineligible_handles,
        'rivals': list(item.get('competing_interpretations') or ()),
        'reconsideration_conditions': list(item.get('reconsideration_conditions') or ()),
        'remaining_consequential_question': item.get('remaining_consequential_question'),
        'dependency_links': list(item.get('dependency_links') or ()),
        'cluster_ids': list(item.get('cluster_ids') or ()),
        'evidence_handles': ev_handles,
        'dossier_handles': list(item.get('dossier_handles') or ()),
        'cutoff_ms': cutoff_ms,
        'qualified': False,
        'limitations': [
            ('Synthesized from the validated C03 handover item with compact metrics extracted '
             'from eligible evidence_handles; not a full openbot-c03-candidate-dossier-v1 artifact.'
             if has_meas else
             'Synthesized from the validated C03 handover item without eligible symbol-matched '
             'measurements; read raw evidence_handles before asserting numeric claims.')
        ],
    }


def qualify_candidate_dossiers(handover, artifact_loader, *, expected_cutoff_ms):
    """Evidence-qualified C03 dossier transfer (v1.3 host correction 5).

    Only dossiers explicitly declared per candidate in ``dossier_handles``
    (and also listed in that item's ``evidence_handles``) transfer. Each must
    load through the host loader (registry-eligible at C04, on-disk result at
    C03 publication), carry candidate_dossier provenance for the item symbol
    at the handover cutoff, preserve ``tick_reconciled=False`` bar-proxy
    provenance and explicit limitations. Any failure raises ValueError.
    """
    import re as _re
    out = []
    if not isinstance(handover, dict):
        raise ValueError('handover must be an object')
    for tier in ('priority', 'reserve'):
        for item in handover.get(tier) or ():
            if not isinstance(item, dict):
                continue
            declared = item.get('dossier_handles')
            if declared is None:
                continue
            oid = item.get('opportunity_id')
            sym = item.get('symbol')
            ev = set(item.get('evidence_handles') or ())
            if not isinstance(declared, list) or any(not isinstance(h, str) or not _re.fullmatch(r'[a-f0-9]{32}', h) for h in declared) or len(declared) != len(set(declared)):
                raise ValueError(f'{tier} item {oid!r} dossier_handles must be unique 32-hex handles')
            if not set(declared) <= ev:
                raise ValueError(f'{tier} item {oid!r} dossier_handles must also appear in evidence_handles')
            for h in declared:
                try:
                    obj = artifact_loader(h)
                except Exception as exc:
                    raise ValueError(f'dossier {h} for {oid!r} is not host-loadable/eligible: {exc}') from exc
                if not isinstance(obj, dict) or (obj.get('handle') is not None and obj.get('handle') != h):
                    raise ValueError(f'dossier {h} for {oid!r} handle mismatch')
                prov = obj.get('provenance') or {}
                if prov.get('tool') != 'candidate_dossier':
                    raise ValueError(f'handle {h} is not a candidate_dossier artifact (tool={prov.get("tool")!r})')
                if prov.get('symbol') is not None and prov.get('symbol') != sym:
                    raise ValueError(f'dossier {h} provenance symbol {prov.get("symbol")!r} != item symbol {sym!r}')
                if prov.get('cutoff_ms') is not None and prov.get('cutoff_ms') != expected_cutoff_ms:
                    raise ValueError(f'dossier {h} provenance cutoff mismatch')
                rows = obj.get('rows') or []
                row = rows[0] if rows and isinstance(rows[0], dict) else {}
                if row.get('schema') != DOSSIER_SCHEMA or row.get('symbol') != sym or row.get('cutoff_ms') != expected_cutoff_ms:
                    raise ValueError(f'dossier {h} row identity mismatch for {oid!r}')
                for part in ('approx_volume_profile', 'taker_delta_proxy'):
                    sub = row.get(part) or {}
                    if sub.get('tick_reconciled') is not False:
                        raise ValueError(f'dossier {h} {part} must preserve tick_reconciled=False provenance')
                lims = row.get('limitations')
                if not isinstance(lims, list) or any(not isinstance(x, str) or not x.strip() for x in lims):
                    raise ValueError(f'dossier {h} limitations must be explicit strings')
                sup = row.get('supporting_handles') or []
                if any(not isinstance(x, str) or not _re.fullmatch(r'[a-f0-9]{32}', x) for x in sup):
                    raise ValueError(f'dossier {h} supporting_handles must be 32-hex handles')
                card=row.get('microstructure_card')
                if card is not None:
                    if not isinstance(card,dict) or card.get('schema')!='openbot-microstructure-card-v1':raise ValueError('invalid microstructure card')
                    identity=card.get('identity_clocks') or {}
                    if identity.get('symbol')!=sym or identity.get('cutoff_ms')!=expected_cutoff_ms or identity.get('lane')!=row.get('primary_lane') or set(card.get('supporting_handles') or [])!=set(sup):raise ValueError('microstructure card identity/dependency mismatch')
                out.append({
                    'handle': h, 'opportunity_id': oid, 'symbol': sym,
                    'lane': row.get('primary_lane') or prov.get('lane'),
                    'cutoff_ms': row.get('cutoff_ms'),
                    'tick_reconciled': False,
                    'limitations': list(lims),
                    'supporting_handles': list(sup),
                    'anchored_vwap': row.get('anchored_vwap'),
                    'approx_volume_profile': row.get('approx_volume_profile'),
                    'taker_delta_proxy': row.get('taker_delta_proxy'),
                    'multi_timeframe_summary': row.get('multi_timeframe_summary'),
                    'execution_context': row.get('execution_context'),
                    'microstructure_card': row.get('microstructure_card'),
                    'outstanding_questions': row.get('outstanding_questions') or [],
                })
    return out


def build_candidate_dossier(
    *,
    symbol: str,
    lane: str,
    rows: list[dict],
    cutoff_ms: int,
    supporting_handles: list[str] | tuple[str, ...] = (),
    slippage_summary: dict | None = None,
    funding_summary: dict | None = None,
    multi_timeframe_summary: dict | None = None,
    outstanding_questions: list[str] | tuple[str, ...] = (),
    vp_bins: int = 24,
    delta_window: int = 32,
) -> dict:
    """Build a compact, self-contained JSON dossier for a C03 candidate."""
    seg = core.closed_bars(rows, cutoff_ms)
    if not seg:
        raise ValueError(f'no closed bars available for {symbol} {lane}')

    last_bar = seg[-1]
    atr = cm.wilder_atr(seg, 14, cutoff_ms)
    eff = cm.signed_efficiency(seg, 16, cutoff_ms)
    d_vwap = anchored_session_vwap(seg, anchor_kind='daily_utc', cutoff_ms=cutoff_ms)
    w_vwap = anchored_session_vwap(seg, anchor_kind='weekly_utc', cutoff_ms=cutoff_ms)
    vp = approximate_volume_profile(seg, bins=vp_bins, cutoff_ms=cutoff_ms)
    delta = candle_taker_delta_proxy(seg, window_bars=delta_window, cutoff_ms=cutoff_ms)

    limitations = []
    if vp.get('status') == 'bar_approximated':
        limitations.append('Volume profile (POC/VAH/VAL) is bar-approximated, not tick-reconciled.')
    if delta.get('status') == 'bar_approximated':
        limitations.append('Taker delta is a kline taker-buy proxy, not tick-level orderflow.')
        if delta.get('coverage_status') == 'partial':
            limitations.append(f"Partial taker-buy coverage: {delta.get('measured_bars')}/{delta.get('bar_count')} bars.")
    if slippage_summary is None:
        limitations.append('Orderbook slippage not supplied in this dossier.')

    return {
        'schema': 'openbot-c03-candidate-dossier-v1',
        'symbol': symbol,
        'primary_lane': lane,
        'cutoff_ms': cutoff_ms,
        'last_close_ms': last_bar['ct'],
        'last_close': last_bar['c'],
        'bars_evaluated': len(seg),
        'volatility': {
            'wilder_atr_14': atr.get('atr') if atr.get('status') == 'ok' else None,
            'atr_pct_of_close': round((atr['atr'] / last_bar['c']) * 100.0, 4) if atr.get('status') == 'ok' and last_bar['c'] else None,
        },
        'efficiency': {
            'signed_efficiency_16': eff.get('signed_efficiency') if eff.get('status') == 'ok' else None,
        },
        'anchored_vwap': {
            'daily_utc': {
                'status': d_vwap.get('status'),
                'vwap': d_vwap.get('vwap'),
                'anchor_start_ms': d_vwap.get('anchor_start_ms'),
                'formula_bound': True,
            },
            'weekly_utc': {
                'status': w_vwap.get('status'),
                'vwap': w_vwap.get('vwap'),
                'anchor_start_ms': w_vwap.get('anchor_start_ms'),
                'formula_bound': True,
            },
        },
        'approx_volume_profile': {
            'status': vp.get('status'),
            'construct_type': vp.get('construct_type'),
            'tick_reconciled': False,
            'poc': vp.get('poc'),
            'vah': vp.get('vah'),
            'val': vp.get('val'),
            'hvns': vp.get('hvns', []),
            'lvns': vp.get('lvns', []),
        },
        'taker_delta_proxy': {
            'status': delta.get('status'),
            'construct_type': delta.get('construct_type'),
            'tick_reconciled': False,
            'coverage_status': delta.get('coverage_status'),
            'coverage_ratio': delta.get('coverage_ratio'),
            'taker_buy_ratio': delta.get('taker_buy_ratio'),
            'net_delta_pct_of_measured_volume': delta.get('net_delta_pct_of_measured_volume'),
            'unknown_volume_quote': delta.get('unknown_volume_quote'),
        },
        'multi_timeframe_summary': multi_timeframe_summary or {},
        'execution_context': {
            'slippage': slippage_summary,
            'funding': funding_summary,
        },
        'outstanding_questions': list(outstanding_questions or ()),
        'supporting_handles': list(dict.fromkeys(supporting_handles or ())),
        'limitations': limitations,
    }


MICROSTRUCTURE_CARD_GROUPS = (
    'identity_clocks',
    'structure',
    'auction_value',
    'executed_participation',
    'positioning',
    'liquidity',
    'relative_behavior',
    'economics',
    'evidence_quality',
    'unresolved_questions',
)


def build_microstructure_card(
    *,
    candidate_id,
    symbol,
    lane,
    cutoff_ms,
    decision_ms=None,
    venue='binance',
    market='usdm_futures',
    structure=None,
    auction_value=None,
    executed_participation=None,
    positioning=None,
    liquidity=None,
    relative_behavior=None,
    economics=None,
    evidence_quality=None,
    unresolved_questions=None,
    supporting_handles=(),
):
    """Build the lean 10-group descriptive Microstructure Card (Blueprint §4.3).
    - Sparse, non-scoring optional projection preserving exact raw-fact parity.
    - Never fabricates absorption/exhaustion verdicts or a universal opportunity score.
    - Missing optional groups state explicit reason/next_question without blocking unrelated claims.
    """
    def _opt_group(val, missing_reason, next_q):
        if val is None:
            return {'status': 'unavailable', 'reason': missing_reason, 'next_question': next_q}
        if isinstance(val, dict):
            return dict(val)
        return {'status': 'evaluated', 'value': val}

    return {
        'schema': 'openbot-microstructure-card-v1',
        'scoring_applied': False,
        'identity_clocks': {
            'candidate_id': candidate_id,
            'symbol': symbol,
            'venue': venue,
            'market': market,
            'lane': lane,
            'cutoff_ms': cutoff_ms,
            'decision_ms': decision_ms,
        },
        'structure': _opt_group(structure, 'not_measured', 'Measure boundaries, compression, and closed-bar location.'),
        'auction_value': _opt_group(auction_value, 'not_measured', 'Measure anchored VWAP or executed volume profile.'),
        'executed_participation': _opt_group(executed_participation, 'not_measured', 'Measure session-relative volume and executed delta/footprint.'),
        'positioning': _opt_group(positioning, 'not_measured', 'Reuse premium_all/funding_info snapshot or targeted OI/funding history.'),
        'liquidity': _opt_group(liquidity, 'not_measured', 'Measure native L2 depth or Basis orderbook_read.'),
        'relative_behavior': _opt_group(relative_behavior, 'not_measured', 'Compute aligned benchmark residual and pairwise correlation.'),
        'economics': _opt_group(economics, 'c04_owned_or_unmeasured', 'C04 owns exact scenario economics from qualified friction handles.'),
        'evidence_quality': _opt_group(evidence_quality, 'no_handles_bound', 'Bind qualified source handles and provenance clocks.'),
        'unresolved_questions': list(unresolved_questions) if unresolved_questions else [],
        'supporting_handles': list(dict.fromkeys(supporting_handles or ())),
    }
