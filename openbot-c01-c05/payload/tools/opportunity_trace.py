"""Read-only trace of explicitly linked research, preparation and simulated execution."""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
import hashlib
import json
import math
from pathlib import Path
import sqlite3


# Explicit state -> lifecycle clock mapping aligned with c05_state_store.transition_plan
# (`STATE_<state>`) and c05_decision_evidence.STATE_TO_DECISION_KIND.
_STATE_CLOCKS = {
    'ARMED': 'armed',
    'CONDITION_SATISFIED': 'confirmation',
    'ENTRY_ELIGIBLE': 'eligibility',
    'SIM_ORDER_SUBMITTED': 'submission',
    'SIM_PARTIAL_FILL': 'fill',
    'SIM_POSITION_OPEN': 'fill',
}
_EVENT_CLOCKS = {
    **{f'STATE_{state}': clock for state, clock in _STATE_CLOCKS.items()},
    'ARM_PLAN': 'armed',
    'PLAN_ARMED': 'armed',
    'MONITOR_ONLY_PROMOTED': 'armed',
    'TRIGGER_DETECTED': 'trigger',
    'CONDITION_SATISFIED': 'confirmation',
    'QUALITATIVE_CONFIRMED': 'confirmation',
    'ENTRY_ELIGIBLE': 'eligibility',
    'SIM_ORDER_SUBMITTED': 'submission',
    'SIM_FILL': 'fill',
    'PARTIAL_FILL': 'fill',
}
_DECISION_CLOCKS = {
    'plan_armed': 'armed',
    'armed': 'armed',
    'monitor_only_promoted': 'armed',
    'trigger': 'trigger',
    'confirmation': 'confirmation',
    'entry_eligibility': 'eligibility',
    'order_submitted': 'submission',
    'order_submission': 'submission',
    'sim_fill': 'fill',
}
_ATTEMPT_RESET_EVENTS = frozenset(('STATE_SUSPENDED', 'PLAN_SUSPENDED'))
_ATTEMPT_RESET_DECISIONS = frozenset(('suspended',))
_STAGE_RANK = {
    'armed': 1,
    'trigger': 2,
    'confirmation': 3,
    'decision': 4,
    'eligibility': 4,
    'submission': 5,
    'fill': 6,
}
_FILL_STATES = frozenset(('SIM_PARTIAL_FILL', 'SIM_POSITION_OPEN'))
_INTERVALS = {
    'discovery_to_research_ms': ('discovery', 'research'),
    'research_to_preparation_ms': ('research', 'preparation'),
    'preparation_to_arming_ms': ('preparation', 'armed'),
    'trigger_to_decision_ms': ('trigger', 'decision'),
    'eligibility_to_fill_ms': ('eligibility', 'fill'),
    'decision_to_fill_ms': ('decision', 'fill'),
}
_INTRA_ATTEMPT_INTERVALS = ('trigger_to_decision_ms', 'eligibility_to_fill_ms', 'decision_to_fill_ms')


def _clock(value, source):
    return {'ms': value, 'source': source} if type(value) is int and value > 0 else None


def _json_field(row, field):
    value = row.get(field)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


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


def _normalized_event_type(item):
    event_type = item.get('event_type')
    if event_type == 'PLAN_ARMED':
        payload = _json_field(item, 'payload_json')
        state = payload.get('state')
        if state in ('MONITOR_ONLY', 'SUSPENDED'):
            return 'PLAN_' + state
    return event_type


def _decision_eval_ms(item):
    value = item.get('evaluation_ms')
    if type(value) is int and value > 0:
        return value
    payload = _json_field(item, 'payload_json')
    for container in (item.get('evidence_timestamps'), payload.get('evidence_timestamps')):
        if isinstance(container, dict):
            ev = container.get('evaluation_ms')
            if type(ev) is int and ev > 0:
                return ev
    return None


def _is_valid_decision_clock_row(item, kind):
    if kind != 'sim_fill':
        return True
    payload = _json_field(item, 'payload_json')
    reason = str(item.get('reason') or payload.get('reason') or '')
    if reason.upper().startswith('FILL_BLOCKED'):
        return False
    state_to = item.get('state_to') if item.get('state_to') is not None else payload.get('state_to')
    if state_to is not None and state_to not in _FILL_STATES:
        return False
    return True


def _collect_plan_clocks(base_clocks, plan_events, plan_decisions):
    """Build first/last and attempt-scoped clocks without mixing attempts or manufacturing timestamps."""
    timeline = []
    seen_ids = set()
    for idx, item in enumerate(plan_events):
        eid = item.get('event_id')
        dedup_key = ('event', eid) if eid is not None else None
        if dedup_key is not None:
            if dedup_key in seen_ids:
                continue
            seen_ids.add(dedup_key)
        ts = item.get('ts_ms')
        if type(ts) is not int or ts <= 0:
            continue
        timeline.append((ts, 0, idx, 'event', item))
    for idx, item in enumerate(plan_decisions):
        did = item.get('evidence_id')
        dedup_key = ('decision', did) if did is not None else None
        if dedup_key is not None:
            if dedup_key in seen_ids:
                continue
            seen_ids.add(dedup_key)
        ts = item.get('ts_ms')
        eval_ms = _decision_eval_ms(item)
        sort_ts = ts if type(ts) is int and ts > 0 else eval_ms
        if type(sort_ts) is not int or sort_ts <= 0:
            continue
        timeline.append((sort_ts, 1, idx, 'decision', item))
    timeline.sort(key=lambda row: (row[0], row[1], row[2]))

    first_clocks = dict(base_clocks)
    last_clocks = dict(base_clocks)
    attempts = []

    def _new_attempt():
        return {'first': dict(base_clocks), 'last': dict(base_clocks), 'max_rank': 0, 'max_ts': 0, 'has_stage': False}

    cur = _new_attempt()
    pending_reset = False

    def _record_stage(stage, clk):
        nonlocal cur, pending_reset
        if clk is None:
            return
        rank = _STAGE_RANK[stage]
        if stage not in first_clocks:
            first_clocks[stage] = clk
        prev_last = last_clocks.get(stage)
        if prev_last is None or clk['ms'] >= prev_last['ms']:
            last_clocks[stage] = clk

        should_split = False
        if cur['has_stage']:
            if pending_reset and clk['ms'] > cur['max_ts']:
                should_split = True
            elif stage == 'armed' and 'armed' in cur['first'] and clk['ms'] > cur['last']['armed']['ms']:
                should_split = True
            elif rank < cur['max_rank'] and clk['ms'] > cur['max_ts']:
                should_split = True
        if should_split:
            attempts.append(cur)
            cur = _new_attempt()
            pending_reset = False
        elif not cur['has_stage']:
            pending_reset = False

        if stage not in cur['first']:
            cur['first'][stage] = clk
        prev_cur_last = cur['last'].get(stage)
        if prev_cur_last is None or clk['ms'] >= prev_cur_last['ms']:
            cur['last'][stage] = clk
        cur['has_stage'] = True
        if rank > cur['max_rank']:
            cur['max_rank'] = rank
        if clk['ms'] > cur['max_ts']:
            cur['max_ts'] = clk['ms']

    for _, _, _, record_type, item in timeline:
        if record_type == 'event':
            norm_type = _normalized_event_type(item)
            if norm_type in _ATTEMPT_RESET_EVENTS:
                if cur['has_stage']:
                    pending_reset = True
                continue
            stage = _EVENT_CLOCKS.get(norm_type)
            if stage:
                _record_stage(stage, _clock(item.get('ts_ms'), item.get('event_id')))
        else:
            kind = item.get('decision_kind')
            if kind in _ATTEMPT_RESET_DECISIONS:
                if cur['has_stage']:
                    pending_reset = True
                continue
            if not _is_valid_decision_clock_row(item, kind):
                continue
            stage = _DECISION_CLOCKS.get(kind)
            if stage:
                _record_stage(stage, _clock(item.get('ts_ms'), item.get('evidence_id')))
            if kind == 'entry_eligibility':
                eval_clk = _clock(_decision_eval_ms(item), item.get('evidence_id'))
                if eval_clk is not None:
                    _record_stage('decision', eval_clk)

    if cur['has_stage'] or not attempts:
        attempts.append(cur)

    attempt_reports = [
        {
            'attempt_index': i + 1,
            'clocks': att['first'],
            'last_clocks': att['last'],
            'intervals': _intervals(att['first']),
        }
        for i, att in enumerate(attempts)
    ]

    intervals = _intervals(first_clocks)
    if len(attempt_reports) > 1:
        for label in _INTRA_ATTEMPT_INTERVALS:
            _, end_stage = _INTERVALS[label]
            chosen = next((att for att in reversed(attempt_reports) if att['clocks'].get(end_stage)), None)
            intervals[label] = chosen['intervals'][label] if chosen else None

    return first_clocks, last_clocks, intervals, attempt_reports


def _positions_report(positions, events):
    reports = []
    for pos in positions:
        attached = [e for e in events if e.get('position_id') == pos['position_id']]
        funding = [e for e in attached if e['event_type'] == 'SIM_FUNDING_ACCRUAL']
        expected_funding = [e for e in attached if e['event_type'] == 'SIM_FUNDING_EXPECTED']
        booked_boundaries = {
            e['ts_ms'] for e in funding
            if _json_field(e, 'payload_json').get('settlement_status') in ('verified_booked', 'verified_zero_booked', None)
        }
        unresolved_funding = sorted({e['ts_ms'] for e in expected_funding} - booked_boundaries)
        exec_events = [e for e in attached if e['event_type'] in ('SIM_EXIT', 'SIM_PARTIAL_EXIT', 'SIM_FILL')]
        fill_events = [e for e in exec_events if e['event_type'] == 'SIM_FILL']
        exit_events = [e for e in exec_events if e['event_type'] in ('SIM_EXIT', 'SIM_PARTIAL_EXIT')]
        slippage_models = set()
        for e in fill_events:
            assumptions = _json_field(e, 'payload_json').get('assumptions')
            if isinstance(assumptions, dict) and assumptions.get('slippage_model'):
                slippage_models.add(str(assumptions['slippage_model']))
        for e in exit_events:
            model = _json_field(e, 'payload_json').get('slippage_model')
            if model:
                slippage_models.add(str(model))
        funding_status = (
            'incomplete' if unresolved_funding else
            ('booked_without_expected_schedule_audit' if funding else 'full_lifecycle_coverage_unverified')
        )
        coverage = (
            'incomplete funding coverage; full lifecycle cost and excursion verification unavailable'
            if unresolved_funding else
            'full lifecycle cost and excursion verification unavailable'
        )
        reports.append({
            'position_id': pos['position_id'], 'simulated': True, 'status': pos['status'],
            'realized_gross_usd': pos['realized_pnl_usd'], 'configured_fees_usd': pos['incurred_fees_usd'],
            'booked_funding_usd': pos['incurred_funding_usd'] if funding else None,
            'funding_coverage_status': funding_status,
            'unresolved_funding_boundary_count': len(unresolved_funding),
            'funding_receipt_event_ids': [e['event_id'] for e in funding],
            'execution_event_ids': [e['event_id'] for e in exec_events],
            'fill_event_ids': [e['event_id'] for e in fill_events],
            'exit_event_ids': [e['event_id'] for e in exit_events],
            'slippage_models': sorted(slippage_models),
            'measured_liquidity_exit_count': sum(_json_field(e, 'payload_json').get('liquidity_measured') is True
                                                 for e in exit_events),
            'verified_simulated_net_usd': None, 'realized_r': None, 'post_fill_excursions': None,
            'coverage': coverage,
        })
    return reports


def _summarize_operational_costs(rows, linked_plan_ids=None):
    """Separate qualified measured operational costs from unmeasured estimates."""
    if not rows:
        return None
    qualified_usd = 0.0
    qualified_count = 0
    estimated_unmeasured_usd = 0.0
    estimated_unmeasured_count = 0
    for row in rows:
        if linked_plan_ids is not None and row.get('plan_id') not in linked_plan_ids:
            continue
        status = row.get('status')
        if status == 'RELEASED':
            continue
        basis = row.get('usage_basis')
        actual = row.get('actual_usd')
        est = row.get('est_usd')
        if (basis and basis not in ('estimated_unmeasured_host', 'released_unbilled')
                and type(actual) in (int, float) and math.isfinite(actual) and actual >= 0):
            qualified_usd += float(actual)
            qualified_count += 1
        elif type(est) in (int, float) and math.isfinite(est) and est >= 0:
            estimated_unmeasured_usd += float(est)
            estimated_unmeasured_count += 1
    if qualified_count == 0 and estimated_unmeasured_count == 0:
        return None
    return {
        'qualified_actual_usd': round(qualified_usd, 6) if qualified_count else None,
        'qualified_record_count': qualified_count,
        'unmeasured_estimated_usd': round(estimated_unmeasured_usd, 6) if estimated_unmeasured_count else None,
        'unmeasured_record_count': estimated_unmeasured_count,
        'status': 'measured' if (qualified_count and not estimated_unmeasured_count) else (
            'partial' if qualified_count else 'unmeasured_estimated_only'
        ),
    }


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


def build_trace(handover, research, plans, positions, events, decisions, *, operational_costs=None):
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
    linked_plan_ids = set()
    unmatched = 0
    for plan in plans:
        doc = _json_field(plan, 'plan_json')
        identity = doc.get('opportunity_id')
        if (plan.get('bundle_id') == handover['bundle_id'] and identity in opportunities
                and plan.get('symbol') == opportunities[identity].get('symbol')):
            plan_index[identity].append(plan)
            if plan.get('plan_id') is not None:
                linked_plan_ids.add(plan['plan_id'])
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
            first_clocks, last_clocks, intervals, attempts = _collect_plan_clocks(
                clocks, event_index[pid], decision_index[pid]
            )
            exec_entry = {
                'plan_id': pid, 'plan_revision': plan.get('plan_revision'), 'state': plan.get('state'),
                'clocks': first_clocks, 'first_clocks': first_clocks, 'last_clocks': last_clocks,
                'attempt_count': len(attempts), 'attempts': attempts,
                'intervals': intervals,
                'positions': _positions_report(position_index[pid], event_index[pid]),
            }
            if operational_costs is not None:
                exec_entry['operational_costs'] = _summarize_operational_costs(operational_costs, {pid})
            executions.append(exec_entry)
        result.append({'opportunity_id': oid, 'disposition': final.get('disposition') or upstream.get('disposition'),
                       'research_evidence_refs': upstream.get('evidence_handles', []),
                       'source_lineage': final.get('research_lineage'), 'clocks': clocks, 'intervals': _intervals(clocks),
                       'executions': executions,
                       'comparable_economic_deterioration': _compare_economics(upstream.get('initial_economics'),
                                                                                upstream.get('subsequent_economics')),
                       'limitation': 'requires matched direction, geometry, costs and causal observations'})
    trace_out = {'status': 'trace', 'source_run_id': run, 'c04_run_id': handover['c04_run_id'],
                 'bundle_id': handover['bundle_id'], 'state_revision': handover['state_revision'],
                 'opportunities': result, 'unlinked_plan_count': unmatched,
                 'dispositions': dict(Counter(row['disposition'] or 'unknown' for row in result))}
    if operational_costs is not None:
        trace_out['operational_costs'] = _summarize_operational_costs(operational_costs, linked_plan_ids)
    return trace_out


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


def read_operational_costs(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA query_only=ON')
        conn.execute('BEGIN')
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'consultation_budget' not in tables:
            return []
        return [dict(row) for row in conn.execute('SELECT * FROM consultation_budget ORDER BY ts_ms, rowid')]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--handover', required=True, type=Path)
    parser.add_argument('--research-index', type=Path, help='Reviewed opportunity and receipt index with the same source run')
    parser.add_argument('--database', required=True, type=Path, help='Read-only SQLite snapshot of C05 state')
    args = parser.parse_args()
    handover = json.loads(args.handover.read_bytes())
    index = json.loads(args.research_index.read_bytes()) if args.research_index else {}
    costs = read_operational_costs(args.database)
    print(json.dumps(build_trace(handover, index, *read_records(args.database), operational_costs=costs or None),
                     indent=2, allow_nan=False))


if __name__ == '__main__':
    main()
