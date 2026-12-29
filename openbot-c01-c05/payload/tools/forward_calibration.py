"""Read-only Offline Forward Calibration Tool (OpenBot v1.3.2-dev, Blueprint §6.1).

Evaluates archived point-in-time C04 opportunity scenarios against subsequent closed-bar
market observations strictly without hindsight bias or realized P&L fabrication.

Five canonical outcome states:
  1. never_triggered
  2. triggered_and_invalidated
  3. triggered_and_developed_favorable
  4. expired
  5. indeterminable_or_censored (includes intrabar ambiguity and active/censored windows)
"""
import argparse
import json
import math
from statistics import median
from pathlib import Path

OUTCOME_STATES = (
    'never_triggered',
    'triggered_and_invalidated',
    'triggered_and_developed_favorable',
    'expired',
    'indeterminable_or_censored',
)


def _finite_pos(val):
    try:
        f = float(val)
        return f if math.isfinite(f) and f > 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def evaluate_scenario_forward(
    scenario,
    bars,
    *,
    decision_ms,
    horizon_end_ms,
    slippage_rt_bps=None,
    fee_rt_bps=None,
    funding_rt_bps=None,
    favorable_r_threshold=1.0,
):
    """Measure a conditional midpoint illustration from availability-qualified closed bars."""
    direction = scenario.get('direction')
    if direction not in ('long', 'short'):
        raise ValueError(f'unsupported direction: {direction!r}')
    if type(decision_ms) is not int or type(horizon_end_ms) is not int or decision_ms >= horizon_end_ms:
        raise ValueError('decision and horizon require increasing integer clocks')
    entry = scenario.get('entry_region') or {}
    invalidation = scenario.get('invalidation') or {}
    e_lo, e_hi = _finite_pos(entry.get('low')), _finite_pos(entry.get('high'))
    stop = _finite_pos(invalidation.get('level'))
    sign = 1 if direction == 'long' else -1
    result = {
        'scenario_id': scenario.get('scenario_id'), 'outcome': 'indeterminable_or_censored',
        'triggered': False, 'trigger_ms': None, 'entry_contact_ms': None,
        'confirmed_eligibility_ms': None, 'simulated_fill_ms': None,
        'activation_basis': None, 'mfe_r': None, 'mae_r': None, 'realized_pnl': None,
        'net_mfe_r_illustration': None, 'bars_evaluated': 0, 'post_activation_bars': 0,
        'gross_basis': 'conditional_midpoint_illustration', 'economic_outcome_status': 'incomplete',
    }

    def finish(reason, outcome='indeterminable_or_censored', excursions=False):
        result.update(reason=reason, outcome=outcome)
        if not excursions or not result['post_activation_bars']:
            return result
        result['mfe_r'] = round(favorable / risk, 4)
        result['mae_r'] = round(adverse / risk, 4)
        try:
            fees, slippage, funding = map(float, (fee_rt_bps, slippage_rt_bps, funding_rt_bps))
            cost_bps = fees + slippage + funding
            if (any(type(value) is bool for value in (fee_rt_bps, slippage_rt_bps, funding_rt_bps))
                    or min(fees, slippage) < 0 or not math.isfinite(cost_bps)):
                return result
        except (TypeError, ValueError, OverflowError):
            return result
        cost_r = cost_bps * midpoint / (10_000 * risk)
        result.update(assumed_cost_rt_bps=cost_bps, assumed_cost_r=round(cost_r, 4),
                      net_mfe_r_illustration=round(result['mfe_r'] - cost_r, 4),
                      economic_outcome_status='illustrative')
        return result

    if e_lo is None or e_hi is None or e_lo > e_hi or stop is None:
        return finish('missing_or_invalid_geometry')
    midpoint = (e_lo + e_hi) / 2
    risk = sign * (midpoint - stop)
    if risk <= 0 or (stop >= e_lo if sign == 1 else stop <= e_hi):
        return finish('invalidation_overlaps_entry_region')

    target_levels = [_finite_pos(ref.get('level')) for ref in (scenario.get('references') or ())
                     if isinstance(ref, dict)]
    targets = [sign * (level - midpoint) for level in target_levels
               if level is not None and (level > e_hi if sign == 1 else level < e_lo)]
    target_distance = min(targets, default=None)
    expiry = scenario.get('expiry_ms')
    if expiry is not None and type(expiry) is not int:
        return finish('invalid_expiry_clock')

    admitted = []
    for row in bars or ():
        if not isinstance(row, dict):
            return finish('malformed_post_decision_bar')
        start = row.get('open_ms', row.get('t'))
        end = row.get('close_ms', row.get('ct'))
        if type(end) is not int:
            return finish('missing_bar_close_clock')
        if end <= decision_ms or (type(start) is int and start >= horizon_end_ms):
            continue
        if type(start) is not int or start < decision_ms or end <= start or end > horizon_end_ms:
            return finish('bar_overlaps_decision_or_horizon')
        available = row.get('available_ms')
        if type(available) is not int or not end <= available <= horizon_end_ms or row.get('closed') is False:
            return finish('bar_availability_unqualified')
        o, h, l, c = [_finite_pos(row.get(key)) for key in ('o', 'h', 'l', 'c')]
        if any(val is None for val in (o, h, l, c)) or not (l <= min(o, c) <= max(o, c) <= h):
            return finish('malformed_post_decision_bar')
        admitted.append((start, end, available, h, l))

    admitted.sort()
    if not admitted:
        return finish('no_post_decision_bars_censored')
    if admitted[0][0] > decision_ms or any(right[0] - left[1] not in (0, 1)
                                           for left, right in zip(admitted, admitted[1:])):
        return finish('missing_or_overlapping_bar_coverage')

    confirmation = scenario.get('confirmation')
    receipt = scenario.get('eligibility_evidence')
    eligible = None
    if confirmation and isinstance(receipt, dict):
        observed, available = receipt.get('observed_ms'), receipt.get('available_ms')
        if (receipt.get('confirmed') is True and receipt.get('proof_ref')
                and type(observed) is int and type(available) is int
                and decision_ms <= observed <= available <= horizon_end_ms
                and (expiry is None or available <= expiry)):
            eligible = available
    result['confirmed_eligibility_ms'] = eligible
    activation = None
    favorable = adverse = 0.0
    for start, end, available, high, low in admitted:
        result['bars_evaluated'] += 1
        stop_hit = low <= stop if sign == 1 else high >= stop
        favorable_move = high - midpoint if sign == 1 else midpoint - low
        adverse_move = midpoint - low if sign == 1 else high - midpoint
        target_hit = target_distance is not None and favorable_move >= target_distance
        if activation is None:
            if expiry is not None and end > expiry:
                if start < expiry:
                    return finish('bar_overlaps_entry_expiry')
                return finish('expired_before_activation', 'expired')
            touched = low <= e_hi and high >= e_lo
            if touched and result['entry_contact_ms'] is None:
                result['entry_contact_ms'] = end
            if stop_hit:
                if touched:
                    return finish('intrabar_ambiguity_entry_and_invalidation_same_bar')
                return finish('invalidated_before_entry_contact', 'never_triggered')
            if touched and (not confirmation or (eligible is not None and eligible <= start)):
                activation = available
                result.update(triggered=True, trigger_ms=available, activation_basis='illustrative_entry_contact')
            continue
        if start < activation:
            if end > activation and (stop_hit or target_hit):
                return finish('bar_overlaps_activation_with_terminal_touch', excursions=True)
            continue
        # The ordered path within a terminal bar is unknown, so its extremes cannot
        # be attributed to the interval before the terminal event.
        if stop_hit and target_hit:
            return finish('intrabar_ambiguity_target_and_invalidation_same_bar', excursions=True)
        if stop_hit:
            result['invalidation_ms'] = end
            return finish('invalidation_breached_post_trigger', 'triggered_and_invalidated', excursions=True)
        if target_hit:
            favorable = max(favorable, target_distance)
            result['post_activation_bars'] += 1
            return finish('reference_reached_post_activation', 'triggered_and_developed_favorable', excursions=True)
        favorable = max(favorable, favorable_move)
        adverse = max(adverse, adverse_move)
        result['post_activation_bars'] += 1

    if activation is None:
        if confirmation and result['entry_contact_ms'] is not None:
            return finish('contact_without_qualified_entry_confirmation')
        covered_end = admitted[-1][1]
        if expiry is not None and covered_end >= expiry:
            return finish('expired_at_horizon', 'expired')
        if covered_end < horizon_end_ms - 1:
            return finish('terminal_bar_coverage_incomplete')
        return finish('entry_region_not_reached_within_horizon', 'never_triggered')
    if not result['post_activation_bars']:
        return finish('no_qualified_post_activation_bars')
    if favorable / risk >= favorable_r_threshold:
        return finish('favorable_development_observed', 'triggered_and_developed_favorable', excursions=True)
    return finish('horizon_censored_still_active', excursions=True)


def calibrate_archive(records):
    """Aggregate read-only forward calibration summary across sealed archive records."""
    counts = {k: 0 for k in OUTCOME_STATES}
    evaluated = []
    mfe_vals, mae_vals = [], []
    for rec in records:
        res = evaluate_scenario_forward(
            rec['scenario'],
            rec.get('bars') or [],
            decision_ms=rec['decision_ms'],
            horizon_end_ms=rec['horizon_end_ms'],
            slippage_rt_bps=rec.get('slippage_rt_bps'),
            fee_rt_bps=rec.get('fee_rt_bps'),
            funding_rt_bps=rec.get('funding_rt_bps'),
        )
        counts[res['outcome']] += 1
        if res.get('mfe_r') is not None:
            mfe_vals.append(res['mfe_r'])
        if res.get('mae_r') is not None:
            mae_vals.append(res['mae_r'])
        evaluated.append(res)
    return {
        'schema': 'openbot-forward-calibration-v1',
        'read_only': True,
        'total_scenarios': len(evaluated),
        'outcome_counts': counts,
        'mfe_sample_count': len(mfe_vals),
        'mae_sample_count': len(mae_vals),
        'median_mfe_r': round(median(mfe_vals), 4) if mfe_vals else None,
        'median_mae_r': round(median(mae_vals), 4) if mae_vals else None,
        'results': evaluated,
        'limitation': 'Offline point-in-time replay only; no realized fills or causal profitability claims.',
    }


def main(argv=None):
    p = argparse.ArgumentParser(description='Read-only OpenBot offline forward calibration report')
    p.add_argument('--input', required=True, help='JSON file containing list of archived scenario calibration records')
    p.add_argument('--output', help='Optional JSON output path')
    args = p.parse_args(argv)
    records = json.loads(Path(args.input).read_text(encoding='utf-8-sig'))
    report = calibrate_archive(records)
    text = json.dumps(report, indent=2, ensure_ascii=False)
    if args.output:
        Path(args.output).write_text(text + '\n', encoding='utf-8')
    print(text)


if __name__ == '__main__':
    main()
