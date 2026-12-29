"""Read-only trace of explicitly linked research, preparation and simulated execution."""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
import hashlib
import json
import math
from pathlib import Path
import sqlite3


_EVENT_CLOCKS = {
    'ARM_PLAN': 'armed', 'PLAN_ARMED': 'armed', 'TRIGGER_DETECTED': 'trigger',
    'ENTRY_ELIGIBLE': 'eligibility', 'SIM_ORDER_SUBMITTED': 'submission', 'SIM_FILL': 'fill',
}
_DECISION_CLOCKS = {'armed': 'armed', 'trigger': 'trigger', 'entry_eligibility': 'eligibility',
                    'order_submission': 'submission', 'sim_fill': 'fill'}
_INTERVALS = {
    'discovery_to_research_ms': ('discovery', 'research'),
    'research_to_preparation_ms': ('research', 'preparation'),
    'preparation_to_arming_ms': ('preparation', 'armed'),
    'trigger_to_decision_ms': ('trigger', 'decision'),
    'eligibility_to_fill_ms': ('eligibility', 'fill'),
    'decision_to_fill_ms': ('decision', 'fill'),
}


def _clock(value, source):
    return {'ms': value, 'source': source} if type(value) is int and value > 0 else None


def _json_field(row, field):
    value = row.get(field)
    return json.loads(value) if isinstance(value, str) else value or {}


def _intervals(clocks):
    intervals = {}
    for label, (start, end) in _INTERVALS.items():
        first, last = clocks.get(start), clocks.get(end)
        intervals[label] = (last['ms'] - first['ms'] if first and last and first['ms'] <= last['ms'] else None)
    return intervals


def _qualified_handover(handover):
    identity = handover.get('bundle_identity')
    if (handover.get('schema') != 'openbot-c05-wp2-handover-v1' or not isinstance(identity, dict)
            or handover.get('execution_authorized') is not False):
        return False
    digest = hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(',', ':')).encode()).hexdigest()[:24]
    keys = ('source_run_id', 'c04_run_id', 'state_revision')
    return handover.get('bundle_id') == 'c04b-' + digest and all(identity.get(k) == handover.get(k) for k in keys)


def _positions_report(positions, events):
    reports = []
    for pos in positions:
        attached = [e for e in events if e.get('position_id') == pos['position_id']]
        funding = [e for e in attached if e['event_type'] == 'SIM_FUNDING_ACCRUAL']
        fees = [e for e in attached if e['event_type'] in ('SIM_EXIT', 'SIM_PARTIAL_EXIT', 'SIM_FILL')]
        reports.append({
            'position_id': pos['position_id'], 'simulated': True, 'status': pos['status'],
            'realized_gross_usd': pos['realized_pnl_usd'], 'configured_fees_usd': pos['incurred_fees_usd'],
            'booked_funding_usd': pos['incurred_funding_usd'] if funding else None,
            'funding_receipt_event_ids': [e['event_id'] for e in funding],
            'execution_event_ids': [e['event_id'] for e in fees],
            'measured_liquidity_exit_count': sum(_json_field(e, 'payload_json').get('liquidity_measured') is True
                                                 for e in fees if e['event_type'] != 'SIM_FILL'),
            'verified_simulated_net_usd': None, 'realized_r': None, 'post_fill_excursions': None,
            'coverage': 'full lifecycle cost and excursion verification unavailable',
        })
    return reports


def _compare_economics(before, after):
    """Compare independently indexed executable quotes on the same geometry and cost basis."""
    if not isinstance(before, dict) or not isinstance(after, dict):
        return None
    identity = ('scenario_id', 'symbol', 'direction', 'entry_low', 'entry_high', 'invalidation',
                'destination', 'obstacle_refs', 'cost_basis')
    if any(key not in before or before[key] != after.get(key) for key in identity):
        return None
    if not isinstance(before['obstacle_refs'], list) or not before['cost_basis']:
        return None
    if before['direction'] not in ('long', 'short'):
        return None
    clocks = []
    net = []
    sign = 1 if before['direction'] == 'long' else -1
    for point in (before, after):
        observed, available, cutoff = (point.get(key) for key in ('observed_ms', 'available_ms', 'cutoff_ms'))
        if (not point.get('price_evidence_ref') or not point.get('cost_evidence_ref')
                or any(type(clock) is not int for clock in (observed, available, cutoff))
                or not 0 < observed <= available <= cutoff):
            return None
        quote, low, high, stop, target, cost = (point.get(key) for key in (
            'entry_quote_with_spread', 'entry_low', 'entry_high', 'invalidation', 'destination', 'remaining_cost_bps'))
        values = (quote, low, high, stop, target, cost)
        if any(type(value) not in (int, float) or not math.isfinite(value) for value in values):
            return None
        if not 0 < low <= quote <= high or min(stop, target) <= 0 or cost < 0:
            return None
        risk = sign * (quote - stop)
        reward = sign * (target - quote)
        if risk <= 0 or reward <= 0:
            return None
        # The executable-side quote already contains spread. Only the separately
        # evidenced remaining cost contributes to this comparison.
        net.append((reward - quote * cost / 10_000) / risk)
        clocks.append(cutoff)
    if clocks[1] <= clocks[0]:
        return None
    return {'initial_assumed_net_r': round(net[0], 6), 'subsequent_assumed_net_r': round(net[1], 6),
            'change_r': round(net[1] - net[0], 6), 'cutoff_ms': clocks,
            'confirmation_interval': after.get('confirmation_ref') if after.get('confirmation_ref') else None,
            'certainty_comparison': after.get('certainty_change') if after.get('certainty_evidence_ref') else None,
            'basis': 'causal matched geometry with assumed remaining costs'}


def build_trace(handover, research, plans, positions, events, decisions):
    """Use exact run/opportunity/bundle/plan/position identifiers. Missing joins stay visible."""
    if not _qualified_handover(handover):
        return {'status': 'handover_unbound', 'unlinked_plan_count': len(plans), 'opportunities': []}
    run = handover['source_run_id']
    if research.get('run_id') != run:
        research = {}
    research_by_id = {o['opportunity_id']: o for o in research.get('opportunities', ())
                      if o.get('opportunity_id')}
    opportunities = {o['opportunity_id']: o for o in handover.get('opportunities', ())}
    plan_index = defaultdict(list)
    unmatched = 0
    for plan in plans:
        doc = _json_field(plan, 'plan_json')
        identity = doc.get('opportunity_id')
        if (plan.get('bundle_id') == handover['bundle_id'] and identity in opportunities
                and plan.get('symbol') == opportunities[identity].get('symbol')):
            plan_index[identity].append(plan)
        else:
            unmatched += 1
    event_index, decision_index, position_index = (defaultdict(list) for _ in range(3))
    for collection, index in ((events, event_index), (decisions, decision_index), (positions, position_index)):
        for record in collection:
            index[record.get('plan_id')].append(record)
    result = []
    for oid in dict.fromkeys([*opportunities, *research_by_id]):
        upstream = research_by_id.get(oid, {})
        final = opportunities.get(oid, {})
        clocks = {
            'discovery': _clock(upstream.get('discovery_available_ms'), upstream.get('discovery_ref')) if upstream.get('discovery_ref') else None,
            'research': _clock(upstream.get('research_published_ms'), upstream.get('publication_ref')) if upstream.get('publication_ref') else None,
            'preparation': _clock(handover.get('published_ms'), handover['bundle_id']) if final else None,
        }
        executions = []
        for plan in plan_index[oid]:
            pid = plan['plan_id']
            plan_clocks = dict(clocks)
            for item in event_index[pid]:
                name = _EVENT_CLOCKS.get(item['event_type'])
                if name and name not in plan_clocks:
                    plan_clocks[name] = _clock(item['ts_ms'], item['event_id'])
            for item in decision_index[pid]:
                name = _DECISION_CLOCKS.get(item['decision_kind'])
                if name and name not in plan_clocks:
                    plan_clocks[name] = _clock(item['ts_ms'], item['evidence_id'])
                if item['decision_kind'] == 'entry_eligibility' and 'decision' not in plan_clocks:
                    plan_clocks['decision'] = _clock(item.get('evaluation_ms'), item['evidence_id'])
            executions.append({'plan_id': pid, 'plan_revision': plan.get('plan_revision'), 'state': plan.get('state'),
                               'clocks': plan_clocks, 'intervals': _intervals(plan_clocks),
                               'positions': _positions_report(position_index[pid], event_index[pid])})
        result.append({'opportunity_id': oid, 'disposition': final.get('disposition') or upstream.get('disposition'),
                       'research_evidence_refs': upstream.get('evidence_handles', []),
                       'source_lineage': final.get('research_lineage'), 'clocks': clocks, 'intervals': _intervals(clocks),
                       'executions': executions,
                       'comparable_economic_deterioration': _compare_economics(upstream.get('initial_economics'),
                                                                                upstream.get('subsequent_economics')),
                       'limitation': 'requires matched direction, geometry, costs and causal observations'})
    return {'status': 'trace', 'source_run_id': run, 'c04_run_id': handover['c04_run_id'],
            'bundle_id': handover['bundle_id'], 'state_revision': handover['state_revision'],
            'opportunities': result, 'unlinked_plan_count': unmatched,
            'dispositions': dict(Counter(row['disposition'] or 'unknown' for row in result))}


def read_records(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA query_only=ON')
        conn.execute('BEGIN')
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        def read(table, order):
            return [dict(row) for row in conn.execute(f'SELECT * FROM {table} ORDER BY {order}, rowid')] if table in tables else []
        return tuple(read(table, order) for table, order in (('plans', 'created_ms'), ('positions', 'opened_ms'),
                     ('events', 'ts_ms'), ('decision_evidence', 'ts_ms')))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--handover', required=True, type=Path)
    parser.add_argument('--research-index', type=Path, help='Reviewed opportunity and receipt index with the same source run')
    parser.add_argument('--database', required=True, type=Path, help='Read-only SQLite snapshot of C05 state')
    args = parser.parse_args()
    handover = json.loads(args.handover.read_bytes())
    index = json.loads(args.research_index.read_bytes()) if args.research_index else {}
    print(json.dumps(build_trace(handover, index, *read_records(args.database)), indent=2, allow_nan=False))


if __name__ == '__main__':
    main()
