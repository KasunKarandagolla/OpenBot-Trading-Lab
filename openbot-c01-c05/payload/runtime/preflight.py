"""Request routing and economical deterministic preflight attention report (Spec §8).

All quantitative indicators are strictly ATTENTION SIGNALS, never rigid mechanical triggers.
Targeted preflight inspects only observed scope and never asserts whole-market stability.
"""
import math
import statistics as st
import time

import comp01_core as core

PROVISIONAL_PARTIAL_HOURS = 12.0
PROVISIONAL_COMPLETE_HOURS = 24.0
DEFAULT_PREFLIGHT_4H_DEPTH = 210


def route_request_scope(request_text, *, state=None, explicit_scope=None, target_symbols=None, now_ms=None):
    """Route user request to sync_scope and suggested analytical_scope without overriding explicit target scope."""
    now = int(time.time() * 1000) if now_ms is None else now_ms
    text = (request_text or '').strip().lower()
    if explicit_scope in ('complete', 'partial', 'targeted'):
        chosen = explicit_scope
    elif target_symbols:
        chosen = 'targeted'
    elif any(k in text for k in ('targeted', 'only check', 'revalidate')):
        chosen = 'targeted'
    elif 'complete research' in text or 'full research' in text:
        chosen = 'complete'
    elif 'partial research' in text or 'incremental update' in text:
        chosen = 'partial'
    else:
        chosen = 'auto'

    state_valid = bool(isinstance(state, dict) and state.get('schema') == 'openbot-intelligence-state-v2' and state.get('publication_status') in ('published', 'published_partial'))
    last_complete = (state or {}).get('timestamps', {}).get('last_complete_cutoff_ms') if state_valid else None
    elapsed_h = ((now - last_complete) / 3_600_000.0) if isinstance(last_complete, int) and last_complete > 0 else None

    if chosen == 'targeted':
        # Spec §1.1 & §8.2: Cold/invalid state does NOT override an explicit targeted request.
        return {
            'requested_scope': 'targeted',
            'sync_scope': 'targeted',
            'initial_analytical_scope': 'targeted',
            'state_valid': state_valid,
            'elapsed_since_complete_hours': elapsed_h,
            'disclosures': ['Cold or invalid intelligence state; targeted scope preserved as requested — whole-market context not refreshed.'] if not state_valid else [],
        }

    if chosen == 'complete':
        return {
            'requested_scope': 'complete',
            'sync_scope': 'broad',
            'initial_analytical_scope': 'complete',
            'state_valid': state_valid,
            'elapsed_since_complete_hours': elapsed_h,
            'disclosures': [],
        }

    if chosen == 'partial':
        return {
            'requested_scope': 'partial',
            'sync_scope': 'broad',
            'initial_analytical_scope': 'partial' if state_valid else 'complete',
            'state_valid': state_valid,
            'elapsed_since_complete_hours': elapsed_h,
            'disclosures': ['State missing or invalid; recommending complete reassessment after broad sync.'] if not state_valid else [],
        }

    # Generic fresh research request (`Perform fresh market research.`) -> broad sync + preflight decides!
    if not state_valid or elapsed_h is None or elapsed_h >= PROVISIONAL_COMPLETE_HOURS:
        suggested = 'complete'
        reason = 'cold_or_invalid_state' if not state_valid else f'elapsed_{elapsed_h:.1f}h_ge_provisional_24h'
    else:
        suggested = 'partial'
        reason = f'valid_state_elapsed_{elapsed_h:.1f}h_lt_provisional_24h'
    return {
        'requested_scope': 'auto',
        'sync_scope': 'broad',
        'initial_analytical_scope': suggested,
        'routing_reason': reason,
        'state_valid': state_valid,
        'elapsed_since_complete_hours': elapsed_h,
        'disclosures': [],
    }


def _pct(a, b):
    if a is None or b is None or b == 0:
        return None
    return (a / b - 1.0) * 100.0


def _quant(vals):
    if not vals:
        return None
    q = core.quantiles(vals, method='linear')
    return {'n': q['n'], 'p25': q['p25'], 'median': q['p50'], 'p75': q['p75']} if q else None


def compute_preflight_attention(
    *,
    cache,
    cutoff_ms,
    sync_scope,
    universe_taxonomy=None,
    state=None,
    prior_preflight=None,
    target_symbols=None,
    external_news_check=None,
    now_ms=None,
    analytical_depth_4h=DEFAULT_PREFLIGHT_4H_DEPTH,
):
    """Compute economical deterministic Preflight Attention Report (no hard triggers)."""
    t0 = time.perf_counter()
    now = cutoff_ms if now_ms is None else now_ms
    state_valid = bool(isinstance(state, dict) and state.get('schema') == 'openbot-intelligence-state-v2')
    ts = (state or {}).get('timestamps', {}) if state_valid else {}
    last_complete = ts.get('last_complete_cutoff_ms')
    elapsed_h = ((cutoff_ms - last_complete) / 3_600_000.0) if isinstance(last_complete, int) and last_complete > 0 else None

    # 1. Clock & integrity
    clock_integrity = {
        'state_present': state is not None,
        'state_valid': state_valid,
        'prior_publication_status': (state or {}).get('publication_status'),
        'last_complete_cutoff_ms': last_complete,
        'elapsed_since_complete_hours': round(elapsed_h, 3) if elapsed_h is not None else None,
        'provisional_12h_reassessment_due': elapsed_h is not None and elapsed_h >= PROVISIONAL_PARTIAL_HOURS,
        'provisional_24h_complete_due': elapsed_h is None or elapsed_h >= PROVISIONAL_COMPLETE_HOURS,
    }

    # 2. Benchmark structural boundary check (BTCUSDT, ETHUSDT)
    breaches = []
    bstate = (state or {}).get('benchmark_state', {}) if state_valid else {}
    for db in bstate.get('decision_boundaries', []):
        sym = db.get('symbol')
        lane = db.get('lane', '4h')
        level = db.get('level')
        side = db.get('breach_direction')  # 'above' | 'below'
        if not sym or not isinstance(level, (int, float)):
            continue
        bars = cache.load_klines(sym, lane, cutoff_ms=cutoff_ms, limit=1)
        if not bars:
            continue
        close = bars[-1]['c']
        hit = (side == 'above' and close > level) or (side == 'below' and close < level)
        if hit:
            breaches.append({
                'boundary_id': db.get('id'),
                'symbol': sym,
                'lane': lane,
                'level': level,
                'close': close,
                'close_ms': bars[-1]['ct'],
                'direction': side,
            })

    # 3. Broad universe delta (ONLY if sync_scope == 'broad')
    if sync_scope == 'broad' and universe_taxonomy is not None:
        coin_syms = universe_taxonomy['eligible_coin']
        rwa_set = set(universe_taxonomy['coin_rwa'])
        pure_syms = [s for s in coin_syms if s not in rwa_set]
        top50_set = set(universe_taxonomy.get('top50_cohort', []))
        depth_4h = int(analytical_depth_4h)
        bulk_4h = cache.load_klines_bulk(coin_syms, '4h', cutoff_ms=cutoff_ms, limit=depth_4h)
        rets_24h_all, rets_24h_pure, rets_24h_rwa = [], [], []
        rets_24h_top50, rets_24h_rest = [], []
        compressed_4h = 0
        evaluated_4h = 0
        evaluated_rrp32 = 0
        for s in coin_syms:
            rows = bulk_4h.get(s, [])
            if len(rows) >= 7:
                r6 = _pct(rows[-1]['c'], rows[-7]['c'])
                if r6 is not None and math.isfinite(r6):
                    evaluated_4h += 1
                    rets_24h_all.append(r6)
                    (rets_24h_rwa if s in rwa_set else rets_24h_pure).append(r6)
                    (rets_24h_top50 if s in top50_set else rets_24h_rest).append(r6)
            rrp = core.rolling_range_percentile(rows, 32, cutoff_ms=cutoff_ms, past_only=True, tie_mode='midrank')
            if rrp.get('status') == 'ok' and rrp.get('percentile') is not None:
                evaluated_rrp32 += 1
                if rrp['percentile'] <= 25.0:
                    compressed_4h += 1
        adv_all = sum(1 for x in rets_24h_all if x > 0)
        q_all = _quant(rets_24h_all)
        comp_pct = round(100.0 * compressed_4h / evaluated_rrp32, 2) if evaluated_rrp32 else None
        comp_status = 'observed' if evaluated_rrp32 else 'unavailable'
        adv_pct = round(100.0 * adv_all / evaluated_4h, 2) if evaluated_4h else None
        iqr_all = (q_all['p75'] - q_all['p25']) if q_all else None
        material_deltas = None
        prior_ud = (prior_preflight or {}).get('universe_delta') if isinstance(prior_preflight, dict) else None
        if isinstance(prior_ud, dict) and prior_ud.get('status') == 'observed':
            pq = prior_ud.get('returns_24h_pct_all_coin')
            p_iqr = (pq['p75'] - pq['p25']) if isinstance(pq, dict) and pq.get('p75') is not None and pq.get('p25') is not None else None
            material_deltas = {
                'advancing_pct_delta_pp': round(adv_pct - prior_ud['advancing_pct_all_coin'], 2) if (adv_pct is not None and prior_ud.get('advancing_pct_all_coin') is not None) else None,
                'median_ret_24h_delta_pp': round(q_all['median'] - pq['median'], 3) if (q_all and pq and pq.get('median') is not None) else None,
                'dispersion_iqr_24h_delta_pp': round(iqr_all - p_iqr, 3) if (iqr_all is not None and p_iqr is not None) else None,
                'compression_4h_delta_pp': round(comp_pct - prior_ud['compression_4h_pct_le_p25'], 2) if (comp_pct is not None and prior_ud.get('compression_4h_pct_le_p25') is not None) else None,
                'prior_cutoff_ms': prior_preflight.get('cutoff_ms'),
            }
        universe_delta = {
            'status': 'observed',
            'eligible_coin': len(coin_syms),
            'evaluated_4h_24h_ret': evaluated_4h,
            'rwa_count': len(rwa_set),
            'index_excluded': len(universe_taxonomy.get('index_symbols', [])),
            'advancing_pct_all_coin': adv_pct,
            'returns_24h_pct_all_coin': q_all,
            'returns_24h_pct_crypto_only': _quant(rets_24h_pure),
            'returns_24h_pct_rwa_only': _quant(rets_24h_rwa),
            'returns_24h_pct_top50': _quant(rets_24h_top50),
            'returns_24h_pct_outside_top50': _quant(rets_24h_rest),
            'compression_4h_pct_le_p25': comp_pct,
            'compression_4h_status': comp_status,
            'compression_4h_evaluated': evaluated_rrp32,
            'compression_4h_compressed_count': compressed_4h,
            'compression_4h_depth_bars': depth_4h,
            'material_change_vs_prior': material_deltas,
        }
    else:
        universe_delta = {
            'status': 'not_observed_targeted_scope',
            'target_symbols': list(target_symbols or []),
            'note': 'Whole-market stability is NOT asserted after targeted sync.',
        }

    # 4. Active dependencies requiring revalidation
    reval_hyps = [
        {'id': h['id'], 'tier': h.get('tier'), 'reason': (h.get('transition_history') or [{}])[-1].get('reason')}
        for h in (state or {}).get('hypotheses', [])
        if h.get('state') == 'requires_revalidation'
    ] if state_valid else []

    # 5. External clock & news check (accepts canonical list or legacy {'upcoming_events': [...]} dict defensively)
    raw_ec = (state or {}).get('external_clock', []) if state_valid else []
    if isinstance(raw_ec, dict):
        ec_items = []
        for v in raw_ec.values():
            if isinstance(v, list):
                ec_items.extend(v)
    elif isinstance(raw_ec, list):
        ec_items = raw_ec
    else:
        ec_items = []

    def _ev_ms(ev):
        if not isinstance(ev, dict):
            return None
        if isinstance(ev.get('event_ms'), int):
            return ev['event_ms']
        ts_str = ev.get('time_utc') or ev.get('event_utc')
        if isinstance(ts_str, str):
            try:
                from datetime import datetime
                return int(datetime.fromisoformat(ts_str.replace('Z', '+00:00')).timestamp() * 1000)
            except (ValueError, TypeError):
                return None
        return None

    elapsed_events = []
    for ev in ec_items:
        ems = _ev_ms(ev)
        if ems is not None and (last_complete is None or ems > last_complete) and ems <= now:
            elapsed_events.append(ev)
    news_status = external_news_check or {'status': 'not_checked', 'note': 'Lightweight news check not supplied or offline.'}

    # 2b. Dynamic rolling benchmark references (recomputed cleanly, distinct from fixed causal boundaries)
    dynamic_refs = {}
    for sym in ('BTCUSDT', 'ETHUSDT'):
        for lane in ('4h', '1h'):
            rows = cache.load_klines(sym, lane, cutoff_ms=cutoff_ms, limit=40)
            if len(rows) >= 32:
                vw = core.vwap(rows, method='quote_base', cutoff_ms=cutoff_ms, last_n=32)
                if vw.get('status') == 'ok' and vw.get('vwap'):
                    close = rows[-1]['c']
                    dynamic_refs[f'{sym}:{lane}:qb_vwap_32'] = {
                        'reference_type': 'rolling', 'symbol': sym, 'lane': lane, 'window': 32,
                        'vwap': round(vw['vwap'], 6), 'close': close,
                        'distance_pct': round((close / vw['vwap'] - 1.0) * 100.0, 4),
                        'last_close_ms': rows[-1]['ct'],
                    }

    # 6. Non-binding attention signals & professionally reasoned scope suggestion
    signals = []
    escalation_reasons = []
    change = universe_delta.get('material_change_vs_prior') or {}
    breadth_delta, prior_cutoff = change.get('advancing_pct_delta_pp'), change.get('prior_cutoff_ms')
    if breadth_delta and type(prior_cutoff) is int and prior_cutoff < cutoff_ms:
        signals.append('observed_advancing_share_change')
    if not state_valid:
        signals.append('state_cold_or_invalid')
        escalation_reasons.append('Prior intelligence state is missing or invalid.')
    if clock_integrity['provisional_24h_complete_due']:
        signals.append('provisional_24h_window_elapsed')
        escalation_reasons.append('Provisional 24h reassessment window has elapsed (or no prior complete cutoff).')
    if breaches:
        signals.append(f'benchmark_boundary_breach:{len(breaches)}')
        escalation_reasons.append(f'Benchmark closed beyond {len(breaches)} active decision boundary(ies).')
    if reval_hyps:
        signals.append(f'hypotheses_requiring_revalidation:{len(reval_hyps)}')
        escalation_reasons.append(f'{len(reval_hyps)} hypothesis(es) carry requires_revalidation status.')
    if elapsed_events:
        signals.append(f'elapsed_external_clock_events:{len(elapsed_events)}')
        escalation_reasons.append(f'{len(elapsed_events)} scheduled external_clock event(s) elapsed since prior complete run.')
    if news_status.get('material_shock'):
        signals.append('external_news_shock_reported')
        escalation_reasons.append('Lightweight external news check reported a potentially material shock.')

    if sync_scope == 'targeted':
        suggested_scope = 'targeted'
        escalation_recommended = bool(breaches or news_status.get('material_shock'))
        if escalation_recommended:
            escalation_reasons.append('Targeted scope preserved per request; consider explicit broad/complete escalation.')
    elif not state_valid or clock_integrity['provisional_24h_complete_due'] or breaches or news_status.get('material_shock'):
        suggested_scope = 'complete'
        escalation_recommended = False
    else:
        suggested_scope = 'partial'
        escalation_recommended = False
        if not escalation_reasons:
            escalation_reasons.append('Valid state inside provisional 24h window with no breached benchmark boundaries; retain broad economical math and update changed threads.')

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
    return {
        'schema': 'openbot-preflight-attention-v1',
        'sync_scope': sync_scope,
        'cutoff_ms': cutoff_ms,
        'elapsed_ms': elapsed_ms,
        'clock_and_integrity': clock_integrity,
        'benchmark_boundary_breaches': breaches,
        'dynamic_benchmark_references': dynamic_refs,
        'universe_delta': universe_delta,
        'hypotheses_requiring_revalidation': reval_hyps,
        'elapsed_external_events': elapsed_events,
        'external_news_check': news_status,
        'attention_signals': signals,
        'escalation_reasons': escalation_reasons,
        'suggested_analytical_scope': suggested_scope,
        'escalation_recommended': escalation_recommended,
        'materiality_note': 'All quantities are flexible attention signals for researcher judgment, never rigid automatic triggers.',
    }
