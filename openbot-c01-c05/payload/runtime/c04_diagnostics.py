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
