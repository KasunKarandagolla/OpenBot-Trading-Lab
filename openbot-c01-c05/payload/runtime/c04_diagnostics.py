"""Conservative, matched-construct diagnostics. Never infer acceptance from counts,
parse market prose as a formal claim, or invalidate a higher-TF thesis mechanically.
Inputs must be bound to exact eligible evidence by the host.
"""
from c04_conditions import ms,text
from c04_economics import number


def _anchor(x):
    if not isinstance(x,dict):raise ValueError('anchor object required')
    for k in ('symbol','lane','reference_handle','reference_type','construct'):
        text(x.get(k),k)
    for k in ('level',):number(x.get(k),k,positive=True)
    for k in ('window_start_ms','window_end_ms'):ms(x.get(k),k)
    if x['window_start_ms']>x['window_end_ms']:raise ValueError('reversed window')
    return tuple(x[k] for k in ('symbol','lane','reference_handle','reference_type','construct','level','window_start_ms','window_end_ms'))


def count_claim(claim,measurement):
    """Only checks explicit above/below count assertions using an identical anchor.
    Does not equate a numerical count with professional acceptance/rejection.
    """
    if _anchor(claim['anchor'])!=_anchor(measurement['anchor']):
        return {'status':'not_comparable','reason':'anchor/window/construct mismatch'}
    side=claim.get('side'); count=claim.get('count'); above=measurement.get('above_count'); below=measurement.get('below_count'); total=measurement.get('total')
    if side not in ('above','below') or any(type(v) is not int or v<0 for v in (count,above,below,total)) or above+below>total or count>total:
        raise ValueError('invalid count assertion/measurement')
    observed=above if side=='above' else below
    return {'status':'consistent' if count==observed else 'measured_claim_conflict','claimed':count,'observed':observed,'side':side,'automatic_invalidation':False}


LANE_RANK = {'15m': 1, '1h': 2, '4h': 3, '1d': 4}


def watermark_relation(*,symbol,boundary_symbol,boundary_level,boundary_lane,boundary_observed_ms,local_price,local_lane,local_close_ms,decision_ms):
    """Expose exact later local price relation; interpretation remains with researcher."""
    for t,n in ((boundary_observed_ms,'boundary_observed_ms'),(local_close_ms,'local_close_ms'),(decision_ms,'decision_ms')):ms(t,n)
    level=number(boundary_level,'boundary_level',positive=True); price=number(local_price,'local_price',positive=True)
    if symbol!=boundary_symbol or boundary_lane not in ('1d','4h','1h') or local_lane not in ('4h','1h','15m') or LANE_RANK[local_lane]>=LANE_RANK[boundary_lane] or not boundary_observed_ms<=local_close_ms<=decision_ms:
        return {'status':'not_comparable'}
    return {'status':'diagnostic_only','relation':'above' if price>level else 'below' if price<level else 'equal','signed_distance_pct_of_boundary':100*(price-level)/level,'local_close_ms':local_close_ms,'boundary_observed_ms':boundary_observed_ms,'automatic_invalidation':False}


def summarize_c04_telemetry(spans, *, llm_records=None, total_wall_ms=None, window_start_ms=None, window_end_ms=None):
    """Lightweight WP7 summary for C04 combining interval-union spans and optional host LLM records.

    Strictly preserves `null` (`None`) for unavailable provider model/token fields and
    never labels unattributed wall-clock gaps as pure inference time.
    """
    from diagnostic_spans import summarize_spans

    span_summary = summarize_spans(
        spans or (),
        total_wall_ms=total_wall_ms,
        window_start_ms=window_start_ms,
        window_end_ms=window_end_ms,
    )
    recs = [r for r in (llm_records or ()) if isinstance(r, dict)]
    models = sorted({str(r['model']) for r in recs if r.get('model') is not None})
    prompt_vals = [r['prompt_tokens'] for r in recs if type(r.get('prompt_tokens')) is int and r['prompt_tokens'] >= 0]
    comp_vals = [r['completion_tokens'] for r in recs if type(r.get('completion_tokens')) is int and r['completion_tokens'] >= 0]
    cached_vals = [r['cached_tokens'] for r in recs if type(r.get('cached_tokens')) is int and r['cached_tokens'] >= 0]
    reason_vals = [r['reasoning_tokens'] for r in recs if type(r.get('reasoning_tokens')) is int and r['reasoning_tokens'] >= 0]
    lat_vals = [float(r['latency_ms']) for r in recs if isinstance(r.get('latency_ms'), (int, float)) and not isinstance(r.get('latency_ms'), bool) and r['latency_ms'] >= 0]
    in_bytes = [r['input_bytes'] for r in recs if type(r.get('input_bytes')) is int and r['input_bytes'] >= 0]
    out_bytes = [r['output_bytes'] for r in recs if type(r.get('output_bytes')) is int and r['output_bytes'] >= 0]

    return {
        'schema': 'openbot-c04-telemetry-summary-v1',
        'span_summary': span_summary,
        'llm_record_count': len(recs),
        'provider_model': (models[0] if len(models) == 1 else (models if models else None)),
        'prompt_tokens_total': sum(prompt_vals) if prompt_vals else None,
        'completion_tokens_total': sum(comp_vals) if comp_vals else None,
        'cached_tokens_total': sum(cached_vals) if cached_vals else None,
        'reasoning_tokens_total': sum(reason_vals) if reason_vals else None,
        'latency_ms_total': round(sum(lat_vals), 3) if lat_vals else None,
        'input_bytes_total': sum(in_bytes) if in_bytes else None,
        'output_bytes_total': sum(out_bytes) if out_bytes else None,
        'unattributed_external_wait_or_host_turn_ms': span_summary['unattributed_external_wait_or_host_turn_ms'],
        'unattributed_label': 'unattributed_external_wait_or_host_turn_not_inference',
    }
