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
import hashlib
import json
import math
from collections import Counter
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


def _scenario_identity(scenario):
    identity = dict(scenario)
    identity.pop('eligibility_evidence', None)
    encoded = json.dumps(identity, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


class SealedConfirmationReceipts:
    """Receipts from an owner-reviewed evidence export, pinned outside the scenario archive."""

    def __init__(self, raw, expected_sha256):
        if hashlib.sha256(raw).hexdigest() != expected_sha256:
            raise ValueError('confirmation receipt export hash mismatch')
        def unique_object(pairs):
            result = dict(pairs)
            if len(result) != len(pairs):
                raise ValueError('duplicate keys in confirmation receipt export')
            return result
        export = json.loads(raw, object_pairs_hook=unique_object)
        if not isinstance(export, dict) or export.get('schema') != 'jackal-calibration-confirmations-v1':
            raise ValueError('incorrect confirmation receipt export schema')
        self._proofs = export.get('receipts')
        if not isinstance(self._proofs, dict):
            raise ValueError('expected a confirmation receipt registry')

    def resolve(self, scenario, ref, decision_ms, horizon_end_ms):
        proof = self._proofs.get(ref) if isinstance(ref, str) and ref else None
        if not isinstance(proof, dict) or proof.get('proof_ref') != ref or proof.get('confirmed') is not True:
            return None
        if not isinstance(scenario.get('scenario_id'), str) or not isinstance(scenario.get('symbol'), str):
            return None
        if any(proof.get(key) != scenario.get(key) for key in ('scenario_id', 'symbol', 'timeframe')):
            return None
        try:
            if proof.get('scenario_sha256') != _scenario_identity(scenario):
                return None
        except (TypeError, ValueError):
            return None
        observed = proof.get('observed_ms')
        available = proof.get('available_ms')
        expires = proof.get('valid_until_ms')
        superseded = proof.get('superseded_ms')
        if any(type(clock) is not int for clock in (observed, available, expires)):
            return None
        if not decision_ms <= observed <= available <= min(expires, horizon_end_ms):
            return None
        if superseded is not None and (type(superseded) is not int or superseded <= available):
            return None
        return available, expires, superseded


def _declared_confirmation(scenario):
    if 'confirmation' in scenario:
        return scenario['confirmation']
    conditions = scenario.get('conditions')
    if isinstance(conditions, dict):
        return conditions.get('readiness')
    return None


def _confirmation_required(scenario):
    # Historical geometry-only scenario records omit confirmation entirely.
    # A supplied receipt, condition, or readiness claim cannot use that legacy path.
    flag = scenario.get('confirmation_required')
    conditions = scenario.get('conditions')
    assertive_context = ('eligibility_evidence' in scenario or bool(scenario.get('readiness'))
                        or bool(scenario.get('entry_sequence')) or bool(scenario.get('confirmation_expr')))
    if assertive_context:
        return True
    if 'confirmation' in scenario:
        return not (flag is False and scenario['confirmation'] is None)
    if 'conditions' in scenario:
        return not isinstance(conditions, dict) or conditions.get('readiness') != [] or flag is True
    return 'confirmation_required' in scenario and flag is not False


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
    confirmation_receipts=None,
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
        'net_mfe_r_illustration': None, 'verified_simulated_net_r': None,
        'bars_evaluated': 0, 'post_activation_bars': 0,
        'gross_basis': 'conditional_midpoint_illustration', 'economic_outcome_status': 'incomplete',
    }

    admitted = []
    post_activation_gap = False

    def finish(reason, outcome='indeterminable_or_censored', excursions=False):
        path_status = 'resolved' if outcome != 'indeterminable_or_censored' else 'censored'
        if reason.startswith(('intrabar_ambiguity', 'bar_overlaps_')):
            path_status = 'ambiguous'
        result.update(reason=reason, outcome=outcome, path_status=path_status,
                      path_coverage=(result['bars_evaluated'] / len(admitted)) if admitted else 0.0)
        if not excursions or not result['post_activation_bars']:
            return result
        result['excursion_coverage'] = 'partial' if post_activation_gap or path_status != 'resolved' else 'complete'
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

    confirmation = _confirmation_required(scenario)
    receipt = scenario.get('eligibility_evidence')
    window = None
    if confirmation and isinstance(receipt, dict) and isinstance(confirmation_receipts, SealedConfirmationReceipts):
        declared = _declared_confirmation(scenario)
        if receipt.get('confirmed') is True and isinstance(declared, (dict, list)) and declared:
            window = confirmation_receipts.resolve(scenario, receipt.get('proof_ref'), decision_ms, horizon_end_ms)
    result['confirmed_eligibility_ms'] = window[0] if window else None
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
            qualified = bool(window and window[0] <= start and end <= window[1]
                             and (window[2] is None or end < window[2]))
            if touched and (not confirmation or qualified):
                activation = available
                result.update(triggered=True, trigger_ms=available, activation_basis='illustrative_entry_contact')
            continue
        if start < activation:
            if end > activation:
                post_activation_gap = True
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
    if admitted[-1][1] < horizon_end_ms - 1:
        return finish('terminal_bar_coverage_incomplete', excursions=True)
    if favorable / risk >= favorable_r_threshold:
        return finish('favorable_development_observed', 'triggered_and_developed_favorable', excursions=True)
    return finish('horizon_censored_still_active', excursions=True)


def calibrate_archive(records, *, confirmation_receipts=None):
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
            confirmation_receipts=confirmation_receipts,
        )
        counts[res['outcome']] += 1
        if res.get('excursion_coverage') == 'complete' and res.get('mfe_r') is not None:
            mfe_vals.append(res['mfe_r'])
        if res.get('excursion_coverage') == 'complete' and res.get('mae_r') is not None:
            mae_vals.append(res['mae_r'])
        evaluated.append(res)
    populations = {}
    for path_status in ('resolved', 'ambiguous', 'censored'):
        rows = [res for res in evaluated if res['path_status'] == path_status]
        assumed = [res['net_mfe_r_illustration'] for res in rows if res['net_mfe_r_illustration'] is not None]
        complete_assumed = [res['net_mfe_r_illustration'] for res in rows
                            if res.get('excursion_coverage') == 'complete' and res['net_mfe_r_illustration'] is not None]
        populations[path_status] = {
            'count': len(rows), 'share': len(rows) / len(evaluated) if evaluated else None,
            'reasons': dict(Counter(res['reason'] for res in rows)),
            'gross_excursion_samples': sum(res['mfe_r'] is not None for res in rows),
            'assumed_net_excursion_samples': len(assumed),
            'median_assumed_net_mfe_r': round(median(complete_assumed), 4) if complete_assumed else None,
            'verified_simulated_net_samples': 0,
        }
    return {
        'schema': 'openbot-forward-calibration-v1',
        'read_only': True,
        'total_scenarios': len(evaluated),
        'outcome_counts': counts,
        'path_populations': populations,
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
    p.add_argument('--confirmation-receipts', type=Path, help='Independent sealed confirmation receipt export')
    p.add_argument('--confirmation-receipts-sha256', help='Trusted pin supplied independently of scenario inputs')
    args = p.parse_args(argv)
    if bool(args.confirmation_receipts) != bool(args.confirmation_receipts_sha256):
        p.error('confirmation receipts require both an export and its independently trusted SHA-256')
    receipts = (SealedConfirmationReceipts(args.confirmation_receipts.read_bytes(), args.confirmation_receipts_sha256)
                if args.confirmation_receipts else None)
    records = json.loads(Path(args.input).read_text(encoding='utf-8-sig'))
    report = calibrate_archive(records, confirmation_receipts=receipts)
    text = json.dumps(report, indent=2, ensure_ascii=False)
    if args.output:
        Path(args.output).write_text(text + '\n', encoding='utf-8')
    print(text)


if __name__ == '__main__':
    main()
