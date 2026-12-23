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
    except (TypeError, ValueError):
        return None


def evaluate_scenario_forward(
    scenario,
    bars,
    *,
    decision_ms,
    horizon_end_ms,
    slippage_rt_bps=None,
    fee_rt_bps=None,
    favorable_r_threshold=1.0,
):
    """Evaluate a single sealed scenario against strictly post-decision closed bars.

    Parameters
    ----------
    scenario : dict
        Must contain direction ('long'|'short'), entry_region {'low', 'high'},
        invalidation {'level'}, and optional references list (obstacle/destination).
    bars : list[dict]
        Chronological closed bars with keys ('open_ms'|'t', 'close_ms', 'o', 'h', 'l', 'c').
        Only bars with close_ms > decision_ms and close_ms <= horizon_end_ms are admitted.
    decision_ms : int
        Sealed decision timestamp; bars at or before decision_ms are excluded (zero lookahead).
    horizon_end_ms : int
        Explicit evaluation horizon end timestamp.
    """
    direction = scenario.get('direction')
    if direction not in ('long', 'short'):
        raise ValueError(f'unsupported direction: {direction!r}')
    entry = scenario.get('entry_region') or {}
    inv = scenario.get('invalidation') or {}
    e_lo = _finite_pos(entry.get('low'))
    e_hi = _finite_pos(entry.get('high'))
    inv_lvl = _finite_pos(inv.get('level'))
    if e_lo is None or e_hi is None or e_lo > e_hi or inv_lvl is None:
        return {
            'scenario_id': scenario.get('scenario_id'),
            'outcome': 'indeterminable_or_censored',
            'reason': 'missing_or_invalid_geometry',
            'triggered': False,
            'mfe_r': None,
            'mae_r': None,
            'realized_pnl': None,
        }

    entry_mid = (e_lo + e_hi) / 2.0
    risk = (entry_mid - inv_lvl) if direction == 'long' else (inv_lvl - entry_mid)
    if risk <= 0:
        return {
            'scenario_id': scenario.get('scenario_id'),
            'outcome': 'indeterminable_or_censored',
            'reason': 'nonpositive_point_risk',
            'triggered': False,
            'mfe_r': None,
            'mae_r': None,
            'realized_pnl': None,
        }

    # Strictly admit only post-decision closed bars within horizon
    admitted = []
    for b in (bars or []):
        if not isinstance(b, dict):
            continue
        cms = b.get('close_ms')
        if type(cms) is not int or cms <= decision_ms or cms > horizon_end_ms:
            continue
        hi = _finite_pos(b.get('h'))
        lo = _finite_pos(b.get('l'))
        cl = _finite_pos(b.get('c'))
        if hi is None or lo is None or cl is None or lo > hi:
            return {
                'scenario_id': scenario.get('scenario_id'),
                'outcome': 'indeterminable_or_censored',
                'reason': 'malformed_post_decision_bar',
                'triggered': False,
                'mfe_r': None,
                'mae_r': None,
                'realized_pnl': None,
            }
        admitted.append((cms, lo, hi, cl))
    admitted.sort(key=lambda x: x[0])

    if not admitted:
        return {
            'scenario_id': scenario.get('scenario_id'),
            'outcome': 'indeterminable_or_censored',
            'reason': 'no_post_decision_bars_censored',
            'triggered': False,
            'mfe_r': None,
            'mae_r': None,
            'realized_pnl': None,
        }

    # Nearest forward reference level (if present)
    refs = scenario.get('references') or []
    target_lvl = None
    for r in refs:
        lvl = _finite_pos(r.get('level'))
        if lvl is None:
            continue
        if direction == 'long' and lvl > e_hi:
            target_lvl = lvl if target_lvl is None else min(target_lvl, lvl)
        elif direction == 'short' and lvl < e_lo:
            target_lvl = lvl if target_lvl is None else max(target_lvl, lvl)

    expiry_ms = scenario.get('expiry_ms')
    triggered = False
    trigger_ms = None
    trigger_price = None
    invalidated = False
    invalidation_ms = None
    mfe_price = 0.0
    mae_price = 0.0

    for cms, lo, hi, cl in admitted:
        if expiry_ms is not None and cms > expiry_ms and not triggered:
            return {
                'scenario_id': scenario.get('scenario_id'),
                'outcome': 'expired',
                'reason': 'expired_before_trigger',
                'triggered': False,
                'trigger_ms': None,
                'bars_evaluated': len(admitted),
                'mfe_r': None,
                'mae_r': None,
                'realized_pnl': None,
            }

        inv_hit_bar = (lo <= inv_lvl) if direction == 'long' else (hi >= inv_lvl)
        entry_touched = (lo <= e_hi and hi >= e_lo)

        if not triggered:
            if entry_touched and inv_hit_bar:
                # Intrabar ambiguity: both entry region and invalidation touched on same bar!
                return {
                    'scenario_id': scenario.get('scenario_id'),
                    'outcome': 'indeterminable_or_censored',
                    'reason': 'intrabar_ambiguity_entry_and_invalidation_same_bar',
                    'triggered': None,
                    'trigger_ms': cms,
                    'bars_evaluated': len(admitted),
                    'mfe_r': None,
                    'mae_r': None,
                    'realized_pnl': None,
                }
            if inv_hit_bar:
                return {
                    'scenario_id': scenario.get('scenario_id'),
                    'outcome': 'never_triggered',
                    'reason': 'invalidated_before_entry_trigger',
                    'triggered': False,
                    'trigger_ms': None,
                    'invalidation_ms': cms,
                    'bars_evaluated': len(admitted),
                    'mfe_r': None,
                    'mae_r': None,
                    'realized_pnl': None,
                }
            if entry_touched:
                triggered = True
                trigger_ms = cms
                trigger_price = entry_mid
                # Track same-bar excursion after trigger conservatively
                fav = (hi - trigger_price) if direction == 'long' else (trigger_price - lo)
                adv = (trigger_price - lo) if direction == 'long' else (hi - trigger_price)
                mfe_price = max(mfe_price, max(0.0, fav))
                mae_price = max(mae_price, max(0.0, adv))
                continue
        else:
            fav = (hi - trigger_price) if direction == 'long' else (trigger_price - lo)
            adv = (trigger_price - lo) if direction == 'long' else (hi - trigger_price)
            target_hit = False
            if target_lvl is not None:
                target_hit = (hi >= target_lvl) if direction == 'long' else (lo <= target_lvl)
            if inv_hit_bar and target_hit:
                # Intrabar ambiguity: both target and invalidation touched on same bar!
                return {
                    'scenario_id': scenario.get('scenario_id'),
                    'outcome': 'indeterminable_or_censored',
                    'reason': 'intrabar_ambiguity_target_and_invalidation_same_bar',
                    'triggered': True,
                    'trigger_ms': trigger_ms,
                    'bars_evaluated': len(admitted),
                    'mfe_r': round(max(mfe_price, max(0.0, fav)) / risk, 4),
                    'mae_r': round(max(mae_price, max(0.0, adv)) / risk, 4),
                    'realized_pnl': None,
                }
            mfe_price = max(mfe_price, max(0.0, fav))
            mae_price = max(mae_price, max(0.0, adv))
            if inv_hit_bar:
                invalidated = True
                invalidation_ms = cms
                break

    if not triggered:
        if expiry_ms is not None and horizon_end_ms >= expiry_ms:
            return {
                'scenario_id': scenario.get('scenario_id'),
                'outcome': 'expired',
                'reason': 'expired_at_horizon',
                'triggered': False,
                'trigger_ms': None,
                'bars_evaluated': len(admitted),
                'mfe_r': None,
                'mae_r': None,
                'realized_pnl': None,
            }
        return {
            'scenario_id': scenario.get('scenario_id'),
            'outcome': 'never_triggered',
            'reason': 'entry_region_not_reached_within_horizon',
            'triggered': False,
            'trigger_ms': None,
            'bars_evaluated': len(admitted),
            'mfe_r': None,
            'mae_r': None,
            'realized_pnl': None,
        }

    mfe_r = round(mfe_price / risk, 4)
    mae_r = round(mae_price / risk, 4)
    total_cost_bps = None
    if slippage_rt_bps is not None or fee_rt_bps is not None:
        total_cost_bps = (float(slippage_rt_bps) if slippage_rt_bps is not None else 0.0) + (float(fee_rt_bps) if fee_rt_bps is not None else 0.0)
    cost_r = round(((total_cost_bps / 10000.0) * entry_mid) / risk, 4) if total_cost_bps is not None else None

    if invalidated:
        outcome = 'triggered_and_invalidated'
        reason = 'invalidation_breached_post_trigger'
    elif (target_lvl is not None and mfe_price >= abs(target_lvl - entry_mid)) or mfe_r >= favorable_r_threshold:
        outcome = 'triggered_and_developed_favorable'
        reason = 'favorable_development_observed'
    else:
        outcome = 'indeterminable_or_censored'
        reason = 'horizon_censored_still_active'

    return {
        'scenario_id': scenario.get('scenario_id'),
        'outcome': outcome,
        'reason': reason,
        'triggered': True,
        'trigger_ms': trigger_ms,
        'invalidation_ms': invalidation_ms,
        'bars_evaluated': len(admitted),
        'mfe_r': mfe_r,
        'mae_r': mae_r,
        'assumed_cost_rt_bps': total_cost_bps,
        'assumed_cost_r': cost_r,
        'net_mfe_r_illustration': round(mfe_r - cost_r, 4) if cost_r is not None else None,
        'realized_pnl': None,  # Never fabricate realized fills/P&L without an execution system
    }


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
        'median_mfe_r': round(sorted(mfe_vals)[len(mfe_vals) // 2], 4) if mfe_vals else None,
        'median_mae_r': round(sorted(mae_vals)[len(mae_vals) // 2], 4) if mae_vals else None,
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
