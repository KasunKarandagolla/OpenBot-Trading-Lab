"""Project scanner observations and broker exact read-only research inquiries."""
from dataclasses import asdict, replace
from datetime import timedelta
from decimal import Decimal
from collections import ChainMap, Counter
from contextlib import contextmanager
import re
from types import SimpleNamespace

from .contracts import ContractError, encode, number, utc
from .engine_capabilities import analyze_selected
from .numerics import validate_bars
from .observations import WIDTHS, iso_seconds, screen_receipt
from .query_planner import Query, QueryPlanner, Question
from .research import (EvidenceConflict, Fact, TERMINAL_RESEARCH_CODES, fact_id,
                       register_fact, same_evidence_value)
from .research_loop import EvidenceIndex, require
from .screening import RequestBudget, closed_cutoff, failure_diagnostic, partitions, safe_error


BROAD_FIELDS = ('close', 'width16', 'quiet_percentile', 'progress16',
                'prior_high16', 'prior_low16', 'tr_fraction', 'body_fraction')
POINT_METHODS = ('M25', 'M26', 'M27', 'M29')
EXECUTED_FLOW_METHODS = ('M21', 'M22')
STRUCTURAL_PREDICATES = {
    'F1': (('CONTROLLED_COUNTERLEG','DEFENDED_RESPONSE'), 'Controlled counterleg followed by a defended response'),
    'F2': (('BUFFERED_OUTSIDE_CLOSE','LATER_OUTSIDE_ACCEPTANCE'), 'Buffered break with later outside acceptance of the same boundary'),
    'F4': (('RECLAIM','OPPOSING_INITIATIVE'), 'Boundary reclaim followed by opposing initiative'),
}


def investigation_correction(reason, question):
    operation = question.get('operation') if isinstance(question, dict) else None
    if reason == 'RESEARCH_POINT_SCOPE_REQUIRED':
        return (f'SPECIALIST_POINT takes no start or end and requires one of {", ".join(POINT_METHODS)}. '
                'Use RELATIVE_STRENGTH with an aligned closed window for historical benchmark comparison.')
    if operation == 'SPECIALIST_EVIDENCE' and reason in (
            'RESEARCH_METHOD_UNSUPPORTED', 'QUALIFIED_SPECIALIST_INPUT_UNAVAILABLE'):
        return (f'For an aligned closed window, use SPECIALIST_EVIDENCE with {EXECUTED_FLOW_METHODS[0]} '
                f'for executed trade flow or {EXECUTED_FLOW_METHODS[1]} for footprint, subject to qualified '
                'source coverage. Other methods need an exact qualified retained observation. '
                'Use BAR_FLOW without a method for candle taker aggregates, or SPECIALIST_POINT '
                'without dates for current positioning or depth.')
    if reason == 'RESEARCH_QUESTION_WINDOW':
        return 'Provide closed, timeframe-aligned start and end within the supported 300-bar window.'
    if reason == 'RESEARCH_METHOD_UNSUPPORTED':
        return 'Use METHODS with M01 for swings, F2 for boundaries, or omit method for a comprehensive answer.'
    if reason in ('FORMULA_SCOPE_REQUIRED', 'FORMULA_CURRENT_CUTOFF_REQUIRED'):
        return 'Use the requested timeframe’s latest closed cutoff. Omit method, start and normally end.'
    if reason == 'FORMULA_ARGUMENTS_REQUIRED':
        return ('FORMULA_EVALUATE takes expression, units and minimum_bars. '
                'FORMULA_SCREEN takes rules with formula, operator and threshold.')
    if operation in ('FORMULA_EVALUATE','FORMULA_SCREEN'):
        if reason and any(code in reason for code in ('403','429','451','COOLDOWN','ROUTE_DISABLED')):
            return 'Respect the source restriction and check retained or native evidence for this question.'
        return ('Check the formula scope and available source support. If the operation cannot answer, '
                'test the same distinction with a simpler expression or compatible closed history.')
    return None


def _number(value, units):
    return {'value': value, 'units': units}


COMPARISON_FIELDS = {
    'close': ('USDT_PER_BASE', 'Last closed candle price'),
    'prior_low16': ('USDT_PER_BASE', 'Lowest low of the preceding sixteen closed bars'),
    'prior_high16': ('USDT_PER_BASE', 'Highest high of the preceding sixteen closed bars'),
    'width16': ('FRACTION', 'High minus low over sixteen closed bars ending at cutoff, divided by last close'),
    'tr_fraction': ('FRACTION', 'Last closed true range divided by the previous close'),
    'quiet_percentile': ('PERCENTILE_FRACTION', 'Width rank within the contractâ€™s earlier closed-bar baseline'),
    'quote_rvol32': ('QUOTE_VOLUME_RATIO', 'Last closed quote volume divided by the previous thirty-two barsâ€™ median'),
    'progress16': ('GROSS_PRICE_RATIO', 'Last close divided by the close sixteen bars earlier; unity is flat'),
}


def comparison_measurement(index, row, field, as_of):
    """Resolve only fields actually displayed by the broad comparison."""
    if field not in COMPARISON_FIELDS:
        return None
    item = index.get(row['payload'].get('field_ids', {}).get(field))
    if (not item or item['qualification'] != 'QUALIFIED'
            or (item['symbol'], item['timeframe'], item['cutoff']) !=
               (row['symbol'], row['timeframe'], row['cutoff'])
            or item['available_at'] and utc(item['available_at']) > utc(as_of)):
        return None
    measurement = item['numbers'].get(field)
    if not measurement or measurement['units'] != COMPARISON_FIELDS[field][0]:
        return None
    return item


DISCOVERY_EVENTS = {
    'F1':'continuation', 'F2':'boundary', 'F3':'quiet_and_expansion',
    'F4':'reversal_and_countertrend', 'F5':'failed_reversal',
    'F6':'balance_and_rotation', 'F7':'value', 'F8':'relative_divergence', 'F9':'post_shock',
}


def discovery_channels(payload, values, position, *, nominated, new_listing):
    families=payload.get('families',{})
    m=payload.get('measurements',{})
    views={DISCOVERY_EVENTS[f] for f,row in families.items()
           if row['status']=='COMPUTED' and row['events']}
    if any(witness['status']=='COMPUTED' and witness['stage']=='INVALIDATED'
           for row in families.values() for witness in (row, *row.get('alternatives', ()))):
        views.add('structural_failure')
    if 'DIRECT' in families.get('F2',{}).get('details',{}).get('break_types',()):
        views.add('direct_break')
    if 'PRESSURED' in families.get('F2',{}).get('details',{}).get('break_types',()):
        views.add('pressure')
    if values.get('quiet_percentile',Decimal(1))<=Decimal('.2'):
        views.add('quiet')
    if m.get('width_log_change') is not None and m['width_log_change']<0:
        views.add('developing_contraction')
    if m.get('log_pace_change_per_bar') is not None:
        previous=m['previous_log_return']
        if previous*m['log_pace_change_per_bar']<0:
            views.add('weakening_previous_direction')
    relative=families.get('F8',{}).get('details',{}).get('latest_relative',{})
    if relative.get('raw_relative_sum_log') is not None:
        views.add('relative_context')
        change=relative.get('residual_change_log')
        if change:
            views.add('adjusted_relative_strengthening' if change>0 else 'adjusted_relative_weakening')
    if position in {'ABOVE','BELOW'}:
        views.add('outside_prior_scalar_range')
    balance=payload.get('balance')
    if (balance and not balance['established'] and balance['span_atr']>=2
            and balance['efficiency'] is not None and balance['efficiency']<=Decimal('.35')
            and min(balance['lower_touch_episodes'],balance['upper_touch_episodes'])>=1):
        views.add('developing_balance')
    if 'quote_rvol32' in values or m.get('signed_taker_quote_fraction') is not None:
        views.add('participation')
    if new_listing:
        views.add('new_listing')
    if not nominated:
        views.add('outside_legacy_nominations')
    if not (views - {'outside_legacy_nominations','participation','new_listing'}) and (
            values.get('tr_fraction',0)>values.get('width16',1)
            or m.get('log_return',0)*m.get('previous_log_return',0)<0):
        views.add('unclassified_anomaly')
    return sorted(views)


def research_overview(run_id, index, members, coverage, context, external, as_of, *, references=None):
    """Project the existing index into one overview and an all-contract CSV."""
    import csv
    import io
    from statistics import median

    def cutoffs_match(row, cutoff):
        return row['cutoff'] is not None and utc(row['cutoff']) == utc(cutoff)

    scope_rows = coverage.get('assessment_obligations', {})
    universe = index.items.get(scope_rows.get('universe', {}).get('id'), {})
    names = sorted(universe.get('payload', {}).get('eligible', members))
    rows = {(r['symbol'], r['timeframe']): r for r in index.items.values() if r['kind'] == 'BROAD_SCOPE'}
    text = io.StringIO(newline='')
    writer = csv.writer(text, lineterminator='\n')
    structural = any('structural_status_counts' in row for row in coverage.get('price_coverage',{}).values())
    discovery = {(r['symbol'],r['timeframe']):r for r in index.items.values() if r['kind']=='DISCOVERY'}
    transition_fields=('log_return','log_pace_change_per_bar','signed_efficiency','width_log_change',
                       'realized_log_motion','signed_taker_quote_fraction','quote_volume_block_ratio')
    relative_fields=('raw_relative_sum_log','residual_sum_log','residual_change_log')
    writer.writerow(('symbol', 'timeframe', 'cutoff', 'temporal_status', 'qualification',
                     'evidence_id', 'close_vs_prior_range', 'progress16_divided_by_btc', *COMPARISON_FIELDS,
                     *(['evidence_ref'] if references else []),
                     *(('structural_status','structure_evidence_id','discovery_channels','legacy_nominated',
                         *transition_fields,*relative_fields,'structure_evidence_ref',
                         'closed_higher_lane_context') if structural else ())))
    lanes = {}
    presented = set(context) | {row['id'] for row in scope_rows.values()}
    for tf, scope in coverage.get('price_coverage', {}).items():
        cutoff = scope['cutoff']
        temporal = ('DATED' if utc(cutoff) < utc(closed_cutoff(as_of, tf)) else 'AT_SNAPSHOT_CUTOFF')
        distributions = {field: [] for field in COMPARISON_FIELDS if field not in
                         ('close', 'prior_low16', 'prior_high16')}
        relative = {}
        range_counts = Counter()
        evidence_ids = []
        lane_payload=index.items.get(scope_rows.get(tf,{}).get('id'),{}).get('payload',{})
        statuses=lane_payload.get('structure',{})
        channel_counts=Counter()
        examples={}
        btc_row=rows.get(('BTCUSDT',tf))
        btc_value=None
        if btc_row and cutoffs_match(btc_row,cutoff):
            btc_item=comparison_measurement(index.items,btc_row,'progress16',as_of)
            if btc_item:
                btc_value=Decimal(str(btc_item['numbers']['progress16']['value']))
        for name in names:
            row = rows.get((name, tf))
            if row is not None and (not cutoffs_match(row,cutoff)
                    or row['available_at'] and utc(row['available_at'])>utc(as_of)):
                row = None
            values = {}
            for field in COMPARISON_FIELDS:
                item = comparison_measurement(index.items, row, field, as_of) if row else None
                if item:
                    values[field] = Decimal(str(item['numbers'][field]['value']))
            close, low, high = (values.get(k) for k in ('close','prior_low16','prior_high16'))
            position = 'UNKNOWN'
            if None not in (close, low, high) and low <= high:
                position = 'ABOVE' if close > high else 'BELOW' if close < low else 'INSIDE_OR_AT'
            range_counts[position] += 1
            if values:
                presented.add(row['id'])
                evidence_ids.append(row['id'])
            for field in distributions:
                if field in values:
                    distributions[field].append(values[field])
            if 'progress16' in values:
                relative[name] = values['progress16']
            extra=()
            if structural:
                status=statuses.get(name,{})
                structural_id=status.get('evidence_id')
                item=index.items.get(structural_id,{})
                payload=item.get('payload',{}) if not item.get('available_at') or utc(item['available_at'])<=utc(as_of) else {}
                nominated=bool(row and row['nominated'] or item.get('nominated'))
                views=discovery_channels(payload,values,position,nominated=nominated,
                    new_listing=scope.get('exceptions',{}).get(name,{}).get('reason')=='DOCUMENTED_NEW_LISTING_WARMUP')
                channel_counts.update(views)
                m=payload.get('measurements',{})
                families=payload.get('families',{})
                relative_view=families.get('F8',{}).get('details',{}).get('latest_relative',{})
                for family, primary in families.items():
                    for witness in (primary,*primary.get('alternatives',())):
                        if witness['status']!='COMPUTED' or not witness['events']:
                            continue
                        group=(family,witness['stage'])
                        age=witness['structural_age_bars']
                        example={'family':family,'stage':witness['stage'],'symbol':name,
                            'direction':witness['direction'],'age_bars':age,
                            'latest_event':witness['events'][-1]['kind'],
                            'ref':references.show(structural_id) if references else structural_id}
                        if group not in examples or age<examples[group]['age_bars']:
                            examples[group]=example
                higher=[]
                for interval in ('1h','4h'):
                    other=discovery.get((name,interval))
                    if (WIDTHS[interval]>WIDTHS[tf] and other and utc(other['cutoff'])<=utc(cutoff)
                            and utc(other['available_at'])<=utc(as_of)):
                        related=references.show(other['id']) if references else other['id']
                        higher.append(f'{interval}={related}')
                extra=(status.get('status'),structural_id,'|'.join(views),nominated,
                       *(m.get(key) for key in transition_fields),
                       *(relative_view.get(key) for key in relative_fields),
                       references.show(structural_id) if references and structural_id else None,'|'.join(higher))
            writer.writerow((name, tf, cutoff, temporal, row['qualification'] if row else 'UNAVAILABLE',
                             row['id'] if values else '', position,
                             str(values['progress16']/btc_value) if btc_value and 'progress16' in values else '',
                             *(str(values[k]) if k in values else '' for k in COMPARISON_FIELDS),
                             *([references.show(row['id']) if values else ''] if references else []),*extra))
        descriptive = {}
        numbers = {}
        for field, values in distributions.items():
            values.sort()
            row = {'observed': len(values), 'eligible': len(names), 'missing': len(names)-len(values)}
            if values:
                row.update(median=median(values), p10=values[round((len(values)-1)*.1)],
                           p90=values[round((len(values)-1)*.9)])
                numbers['median_'+field] = _number(row['median'], COMPARISON_FIELDS[field][0])
                if field in ('quote_rvol32','progress16','quiet_percentile'):
                    threshold = {'quote_rvol32': Decimal('1'), 'progress16': Decimal('1'),
                                 'quiet_percentile': Decimal('.25')}[field]
                    quiet = field == 'quiet_percentile'
                    count = sum((v <= threshold if quiet else v > threshold) for v in values)
                    row['proportion'] = {'comparison': 'AT_OR_BELOW' if quiet else 'ABOVE',
                                         'threshold': threshold, 'count': count,
                                         'denominator': len(values),
                                         'fraction': Decimal(count)/len(values)}
                    numbers['fraction_'+field] = _number(row['proportion']['fraction'], 'FRACTION')
            descriptive[field] = row
        btc = relative.get('BTCUSDT')
        compared = [r for n,r in relative.items() if n != 'BTCUSDT'] if btc is not None else []
        payload = {'cutoff': cutoff, 'temporal_status': temporal, 'distribution': descriptive,
                   'range_positions': dict(range_counts), 'eligible': len(names),
                   'quantiles': 'Median and nearest observed deciles across qualified readings at the stated cutoff',
                   'relative_to_btc': {'benchmark_gross_close_ratio': btc,
                                       'outperformed': sum(v > btc for v in compared) if compared else 0,
                                       'compared': len(compared)}}
        if structural:
            progress=sorted(relative.values())
            payload['breadth_and_dispersion']={'advancing':sum(v>1 for v in progress),
                'declining':sum(v<1 for v in progress),'observed':len(progress),'eligible':len(names),
                'gross_return_interquartile_range':progress[round((len(progress)-1)*.75)]-
                    progress[round((len(progress)-1)*.25)] if progress else None}
        aggregate = index.add('BROAD_DISTRIBUTION', '', tf, cutoff, payload, numbers=numbers,
                              dependencies=evidence_ids, qualification='QUALIFIED' if numbers else 'UNAVAILABLE',
                              evaluation=True)
        if numbers:
            presented.add(aggregate)
        lanes[tf] = {'distribution_evidence_id': aggregate,
                     'scope_evidence_id': scope_rows.get(tf, {}).get('id'),
                     'coverage': {k:v for k,v in scope.items() if k not in ('routes','exceptions')},
                     'exception_counts': dict(Counter(row['reason'] for row in scope.get('exceptions', {}).values())),
                     **payload}
        if structural:
            lanes[tf]['discovery_channels'] = dict(channel_counts)
            lanes[tf]['formation_examples'] = [examples[key] for key in sorted(examples)]
    context_view = []
    for i in context:
        item = index.items[i]
        claim = item['payload']
        context_view.append({'id':i, **{k:v for k,v in claim.items() if k not in ('missing','evidence_ids')},
                             'missing_count': len(claim.get('missing', ()))})
    if references:
        for lane in lanes.values():
            key = lane['distribution_evidence_id']
            if key in presented:
                lane['distribution_ref'] = references.show(key)
        for row in context_view:
            row['ref'] = references.show(row['id'])
        external = {**external, 'refs':{references.show(key):key for key in external['items']}}
    overview = {'run_id':run_id, 'as_of':as_of, 'universe_evidence_id':scope_rows.get('universe',{}).get('id'),
                'eligible_contracts':len(names), 'acquisition_complete':coverage.get('acquisition_complete', False),
                'lanes':lanes, 'benchmark_and_market_context':context_view,
                'source_faults':coverage.get('source_faults', []), 'external_context':external,
                'measurement_definitions':{k:{'units':v[0], 'definition':v[1]} for k,v in COMPARISON_FIELDS.items()},
                'comparison_notes':'CSV includes every eligible contract per lane. Empty cells are unavailable. '
                    'Range position uses close versus the two prior boundaries. The comparison ratio divides '
                    'same-cutoff gross close ratios and differs from structural relative-strength methods.',
                **({'transition_notes':'Filter discovery_channels in observations.csv; each row can be in several. '
                    'Inspect the structure_evidence_ref for reconstructed transitions and source scope. '
                    'Use METHODS with the exact window for a detailed family or methodology inquiry. '
                    'Formation examples illustrate phases in this lane. The CSV retains all eligible rows. '
                    'Relative columns show log-return blocks against an aligned benchmark with a prior-only fit. '
                    'The named F8 condition uses descriptive conventions. '
                    'Widths and realized motion are fractions or log units; signed taker fraction is candle aggregate. '
                    'Shared candle evidence and trial transitions do not establish a supported formation.'}
                   if structural else {}),
                'trade_authorization':False}
    return overview, text.getvalue(), presented


def qualified_reading(scope):
    return (scope.get('complete') is True and scope.get('verdict') == 'SUPPORTED'
            and scope.get('claim_qualification') in {'QUALIFIED_SELECTED_INPUTS', 'QUALIFIED_REGISTERED_SCOPE'})


def qualify_screen_reading(observation):
    """A certificate still needs evidence for the individual closed-window reading."""
    o = observation
    if (o.get('value') is None or o.get('verdict') != 'SUPPORTED'
            or utc(o['window_end_utc']) != utc(o['requested_cutoff_utc'])
            or utc(o['received_at_utc']) < utc(o['window_end_utc'])):
        return o
    count = o.get('observed_history_bars')
    status = o.get('history_status')
    if count is None and o.get('measurement_id') == 'close' and o['required_closed_bars'] == 1:
        last = o.get('source_reported_closed_close')
        try:
            if last is not None and number(last, positive=True) == number(o['value'], positive=True):
                count, status = 1, 'ALIGNED_OUTPUT_CLOSE'
        except ContractError:
            return o
    if type(count) is not int or count < o['required_closed_bars']:
        return o
    return {**o, 'complete': True, 'claim_qualification': 'QUALIFIED_REGISTERED_SCOPE',
            'observed_history_bars': count, 'history_status': status,
            'source_scope': 'REGISTERED_BINANCE_FUTURES_EXPRESSION_AND_WINDOW'}


class ResearchEvidence:
    def __init__(self, report, *, members, facts, cards, references, histories, api, client, sources,
                 live_scope, clock, config, quarantined, supplemental=(), pulse=(), inventory=None, invalidated=(),
                 acquired_histories=None, structural_time=None):
        self.report = report
        self.members = members
        self.facts = facts
        self.cards = tuple(cards)
        self.references = tuple(references)
        self.histories = dict(histories)
        self.acquired_histories = acquired_histories or {}
        self.broad_discovery = {}
        self.history_reuse = 0
        self.api = api
        self.client = client
        self.live_scope = live_scope
        self.sources = sources
        self.clock = clock
        self.config = config
        self.quarantined = quarantined
        self.index = EvidenceIndex()
        self.nominations = {(row['native_symbol'], row['timeframe']) for row in report['nominations']}
        # Per-question planner validates scope. The shared transport accounts
        # for physical retries, endpoint weights and remaining run time.
        self.inventory = inventory
        self.planner = QueryPlanner(budgets={'broad': 0, 'targeted': 1, 'exception': 0, 'watch': 0})
        self.point_answers = {}
        self.pulse_points = {(batch['kind'], row['native_symbol']):row for batch in pulse
                             if batch['kind'] in ('book', 'premium') for row in batch['observations']}
        self.history_answers = {}
        self.history_faults = {}
        self.room_references = {}
        self.broad_records = {}
        self.invalidated_references = set(invalidated)
        self.answers = {}
        self.formula_budget = RequestBudget(interval_seconds=1 if report['mode'] == 'LIVE' else 0)
        self.context = [self.index.add('CONTEXT', '', 'MARKET', None, claim,
                                       dependencies=claim['evidence_ids'])
                        for claim in report.get('context', {}).get('claims', ())]
        for name, member in sorted(members.items()):
            self.index.add('INSTRUMENT', name, 'MARKET', None,
                           {'identity': asdict(member), 'quarantined': name in quarantined})
        registered = {o['id']: (pack_id, o) for pack_id, o in supplemental}
        registered.update({o['id']:('REPLACED_REMOTE_READING',o)
                           for o in report.get('overridden_provider_readings', ())})
        for pack in report['packs']:
            tf = pack['timeframe']
            for symbol, row in pack['measurements'].items():
                scalar_ids = {}
                for field, value in row['values'].items():
                    scope = row['fields'][field]
                    units = scope.get('units') or pack['column_units'].get(field)
                    qualification = 'QUALIFIED' if qualified_reading(scope) else 'PROVIDER_REPORTED'
                    numbers = {field: _number(value, units)} if (
                        value is not None and units and qualification == 'QUALIFIED') else {}
                    scalar_ids[field] = self.index.add('SCALAR', symbol, tf, report['frozen_cutoffs'][tf],
                        {'measurement': field, 'value': value, 'scope': scope},
                        evidence_id=scope.get('id'), numbers=numbers, nominated=(symbol, tf) in self.nominations,
                        qualification=qualification, available_at=scope.get('received_at_utc'))
                essential_ids = [i for field, i in scalar_ids.items()
                                 if field in BROAD_FIELDS and self.index.items[i]['qualification'] == 'QUALIFIED']
                scope_id = self.index.add('BROAD_SCOPE', symbol, tf, report['frozen_cutoffs'][tf],
                    {'field_ids': scalar_ids, 'received_at': row['received_at'],
                     'orientation': {k: row['values'][k] for k in
                        ('close','quiet_percentile','progress16','width16','quote_rvol32') if k in row['values']}},
                    dependencies=essential_ids, nominated=(symbol, tf) in self.nominations,
                    qualification='QUALIFIED' if essential_ids else 'PROVIDER_REPORTED',
                    available_at=row['received_at'])
                self.broad_records[symbol, tf] = (scope_id, scalar_ids, row)
        for pack_id, observation in registered.values():
            name = observation['instrument']['native_symbol']
            tf = observation['timeframe']
            field = observation['measurement_id']
            scope = observation
            qualified = qualified_reading(scope)
            numbers = {field: _number(observation['value'], observation['units'])} if qualified else {}
            self.index.add('SCALAR', name, tf, observation['window_end_utc'],
                {**scope, 'registered_pack':pack_id}, evidence_id=observation['id'],
                numbers=numbers, nominated=(name, tf) in self.nominations,
                qualification='QUALIFIED' if qualified else 'PROVIDER_REPORTED',
                available_at=scope.get('received_at_utc'))
        for row in report['nominations']:
            self.index.add('NOMINATION', row['native_symbol'], row['timeframe'], row['cutoff'], row,
                           dependencies=(self.broad_records[row['native_symbol'], row['timeframe']][0],)
                           if (row['native_symbol'], row['timeframe']) in self.broad_records else (),
                           nominated=True)
        for batch in pulse:
            for row in batch['observations']:
                self.index.add('POINT_OBSERVATION', row['native_symbol'], 'CURRENT',
                               row['source_time_utc'], row,
                               valid_until=(utc(row['source_time_utc'])+timedelta(
                                   seconds=300 if batch['kind']=='ticker' else 30)).isoformat(),
                               qualification='PROVIDER_REPORTED', available_at=row['received_at_utc'],
                               point_route='M27:1h' if batch['kind']=='premium' else
                               'BOOK' if batch['kind']=='book' else None)
        for pack in report['causal_packs']:
            tf = pack['timeframe']
            for symbol, values in pack.get('positive_observations', {}).items():
                self.index.add('NOMINATION', symbol, tf, report['frozen_cutoffs'][tf],
                               {'observations': values, 'qualification': pack['qualification']},
                               nominated=True)
        for ref in references:
            self._reference(ref)
        for (symbol, tf), (bars, source) in histories.items():
            self._history(symbol, tf, bars, source)
        for f in (*facts.values(), *getattr(self.sources, 'method_observations', {}).values()):
            self._fact(f)
        for row in report['selected_research']:
            self._methods(row['native_symbol'], row['timeframe'],
                          row['source']['cutoff'], row['analytical_engine'],
                          row['source'], histories)
        for card in cards:
            self._card(card, clock())

        if structural_time is not None:
            self._catalogue_transitions(structural_time)

    def _catalogue_transitions(self, remaining):
        from time import monotonic
        from .family_engine import COMPRESSION_VERSION, DISCOVERY_VERSION, VERSION, discovery_transitions
        from .research_loop import PUBLICATION_RESERVE_SECONDS, DELIVERY_RESERVE_SECONDS

        started = monotonic()
        windows = {**self.acquired_histories, **self.histories}
        as_of = self.clock()
        # Allow the existing publication and research exchange reserve to
        # take precedence. Calculations make no additional source requests.
        reserve = PUBLICATION_RESERVE_SECONDS - DELIVERY_RESERVE_SECONDS
        deferred = set()
        faults = {}
        for symbol, tf in sorted(windows, key=lambda key: (key[0], WIDTHS[key[1]])):
            if symbol in self.quarantined:
                continue
            if remaining() <= reserve:
                deferred.add((symbol,tf))
                continue
            bars, source = windows[symbol,tf]
            cutoff = self.report['frozen_cutoffs'][tf]
            if utc(bars[-1].end) != utc(cutoff) or utc(source['receipt']['received_at_utc']) > utc(as_of):
                faults[symbol,tf] = 'CUTOFF_OR_RECEIPT_INCOMPATIBLE'
                continue
            name = 'ETHUSDT' if symbol == 'BTCUSDT' else 'BTCUSDT'
            bench = windows.get((name,tf))
            if bench and (len(bench[0])<len(bars) or bench[0][-1].end_ms!=bars[-1].end_ms
                          or bench[0][-len(bars)].open_ms!=bars[0].open_ms
                          or utc(bench[1]['receipt']['received_at_utc'])>utc(as_of)):
                bench = None
            opts = self.sources.inputs_for(symbol,tf,cutoff,as_of)
            anchor = opts.get('event_anchor')
            anchor_parameters = anchor_scope = None
            anchor_reason = None
            if anchor is not None:
                try:
                    anchor_parameters, anchor_scope = self._discovery_anchor(anchor,symbol,tf,cutoff,as_of)
                except (ContractError, ValueError, TypeError, KeyError, OverflowError):
                    anchor_reason = 'EXTERNAL_ANCHOR_PROVENANCE_UNAVAILABLE_OR_INCOMPATIBLE'
            try:
                snapshot = discovery_transitions(bars,self.members[symbol].tick_size,cutoff=cutoff,as_of=as_of,
                    benchmark=bench[0][-len(bars):] if bench else None,event_anchor=anchor_parameters)
            except (ContractError, ArithmeticError) as error:
                if str(error) in TERMINAL_RESEARCH_CODES:
                    raise
                faults[symbol,tf] = safe_error(error)
                continue
            available = source['receipt']['received_at_utc']
            window = {'start_ms':bars[0].open_ms,'end':cutoff,'bars':len(bars),'source':source,
                      'seed_start_ms':bars[0].open_ms}
            if bench:
                bench_source = bench[1]
                available = max((available,bench_source['receipt']['received_at_utc']),key=utc)
                window['benchmark'] = {'symbol':name,'start_ms':bars[0].open_ms,'end':cutoff,'source':bench_source}
            dependencies = ()
            if anchor_scope:
                available = max((available,anchor_scope['operationally_available_at']),key=utc)
                anchor_id = self.index.add('EVENT_ANCHOR',symbol,tf,cutoff,anchor_scope,
                    qualification='QUALIFIED',available_at=anchor_scope['operationally_available_at'])
                window['external_anchor_id'] = anchor_id
                dependencies = (anchor_id,)
            if anchor_reason:
                snapshot['external_anchor_status'] = anchor_reason
            scope = self.index.add('DISCOVERY_INPUT',symbol,tf,cutoff,window,qualification='DESCRIPTIVE',
                                   dependencies=dependencies,available_at=available)
            record = self.index.add('DISCOVERY',symbol,tf,cutoff,
                {**snapshot,'window_start':iso_seconds(bars[0].open_ms//1000),'version':VERSION,
                 'discovery_version':DISCOVERY_VERSION,'formula_versions':{'F3':COMPRESSION_VERSION},
                 'evaluated_at':as_of,'inputs_available_at':available,
                 'scope':'CLOSED_HISTORY_RECONSTRUCTION','formation_qualification':'TRIAL',
                 'nominated':(symbol,tf) in self.nominations}, dependencies=(scope,), qualification='TRIAL',
                nominated=(symbol,tf) in self.nominations,available_at=as_of)
            self.broad_discovery[symbol,tf] = record
        self.discovery_deferred = deferred
        self.discovery_faults = faults
        self.report['broad_transition_resources'] = {'seconds':monotonic()-started,'history_windows':len(windows),
            'input_bars':sum(len(bars) for bars,_ in windows.values()),'evaluated_windows':len(self.broad_discovery),
            'deferred_windows':len(deferred),'unavailable_windows':len(faults),
            'additional_physical_requests':0}

    @staticmethod
    def _discovery_anchor(anchor,symbol,tf,cutoff,as_of):
        # inputs_for has already restricted this route to certified M19 scope.
        params = {key:anchor[key] for key in ('anchor_ms','anchor_known_at','anchor_reference_id')}
        receipt = anchor['receipt']
        received = receipt['received_at_utc']
        available = anchor['available_at']
        response = anchor['source_response_sha256']
        require((anchor['native_symbol'],anchor['timeframe']) == (symbol,tf)
                and type(params['anchor_ms']) is int
                and utc(params['anchor_known_at']).timestamp()*1000 <= params['anchor_ms']
                and params['anchor_ms'] < utc(cutoff).timestamp()*1000
                and params['anchor_ms'] % (WIDTHS[tf]*1000) == 0
                and isinstance(params['anchor_reference_id'],str) and params['anchor_reference_id']
                and isinstance(anchor['selection_scope'],dict) and anchor['selection_scope']
                and isinstance(anchor['source_id'],str) and anchor['source_id']
                and isinstance(response,str) and re.fullmatch(r'[0-9a-f]{64}',response)
                and response == receipt['response_sha256']
                and utc(params['anchor_known_at']) <= utc(available) <= utc(as_of)
                and utc(params['anchor_known_at']) <= utc(received) <= utc(as_of),
                'DISCOVERY_ANCHOR_SCOPE')
        return params, {**params,'source_id':anchor['source_id'],'source_response_sha256':response,
            'receipt':receipt,'available_at':available,'selection_scope':anchor['selection_scope'],
            'operationally_available_at':max((available,received),key=utc)}

    def coverage(self, inventory):
        current = self.clock()
        names = set(inventory.eligible_symbols)
        exact = (inventory.mode == 'VERIFIED_INVENTORY' and names == set(self.members)
                 and not self.quarantined and bool(names))
        inventory_id = self.index.add('RESEARCH_SCOPE', '', 'MARKET', None,
            {'inventory_hash': inventory.content_sha256, 'source': inventory.source_id,
             'eligible': sorted(names), 'provisional': list(inventory.provisional_symbols),
             'excluded': inventory.excluded, 'quarantine': sorted(self.quarantined),
             'received_at': inventory.received_at_utc, 'exact': exact})
        obligations = {'universe': {'id': inventory_id, 'representatives': [], 'lead_symbols': []}}
        lanes = {}
        selected = {(row['native_symbol'], row['timeframe']) for row in self.report['selected_research']}
        for tf in ('15m', '1h', '4h'):
            covered, exceptions, observations = {}, {}, {}
            cutoff = self.report['frozen_cutoffs'][tf]
            participation_gaps = []
            for n in sorted(names):
                record = self.broad_records.get((n, tf))
                if record is None or n in self.quarantined:
                    exceptions[n] = {'missing': list(BROAD_FIELDS), 'reason': 'NO_QUALIFIED_ROW'}
                    continue
                sid, ids, row = record
                qualified = {k: row['values'][k] for k in ids if
                             qualified_reading(row['fields'][k]) and
                             utc(row['fields'][k]['received_at_utc']) <= utc(current)}
                observations[n] = (sid, qualified)
                if 'quote_rvol32' not in qualified:
                    participation_gaps.append(n)
                missing = set(BROAD_FIELDS) - qualified.keys()
                onboard = self.members[n].onboard_at_utc
                confirmed_short = {f for f in missing if row['fields'].get(f, {}).get('null_reason') == 'INSUFFICIENT_HISTORY'
                                  and onboard and utc(cutoff) - utc(onboard) <
                                  timedelta(seconds=WIDTHS[tf] * self._warmup(f))}
                if missing - confirmed_short or not {'close', 'body_fraction'} <= qualified.keys():
                    exceptions[n] = {'missing': sorted(missing), 'reason': 'ESSENTIAL_MEASUREMENT_UNAVAILABLE',
                                     'acquisition':self.report.get('broad_complement', {}).get(f'{n}/{tf}')}
                else:
                    covered[n] = sid
                    if confirmed_short:
                        exceptions[n] = {'missing': sorted(confirmed_short), 'reason': 'DOCUMENTED_NEW_LISTING_WARMUP'}
            meaningful = {n: row for n, row in observations.items() if n in covered}
            nom = [row for row in self.report['nominations'] if row['timeframe'] == tf]
            routes = Counter(route for row in nom for route in row['routes'])
            lanes[tf] = {'eligible': len(names), 'qualified': len(covered),
                         'reported': len(observations), 'cutoff': cutoff, 'exceptions': exceptions,
                         'participation_unavailable_count': len(participation_gaps),
                         'selected': sum(interval == tf for _, interval in selected), 'routes': dict(routes)}
            structure = {}
            structural_states = Counter()
            for n in sorted(names):
                key = (n,tf)
                row_id = self.broad_discovery.get(key)
                families = self.index.items[row_id]['payload']['families'] if row_id else {}
                states = Counter(f['status'] for f in families.values())
                invalidated = sum(f['status']=='COMPUTED' and f['stage']=='INVALIDATED' for f in families.values())
                active = states['COMPUTED']-invalidated
                states['COMPUTED'] = active
                if invalidated:
                    states['INVALIDATED'] = invalidated
                structural_states.update({k:v for k,v in states.items() if v})
                no_event = states['NO_EVENT_IN_COMPLETE_WINDOW']
                evaluated = active+invalidated+no_event
                if row_id:
                    state = ('OBSERVED_TRANSITIONS' if active else 'OBSERVED_INVALIDATION' if invalidated else
                        'MIXED_STALE_AND_NO_EVENT' if no_event and states['STALE'] else 'OBSERVED_NO_EVENT' if no_event else
                        'HISTORICAL_STALE' if states['STALE'] else 'INSUFFICIENT_HISTORY' if states['INSUFFICIENT_HISTORY']
                        else 'UNAVAILABLE')
                elif key in getattr(self,'discovery_deferred',()) or self.report.get(
                        'broad_complement',{}).get(f'{n}/{tf}') == 'DEFERRED_FOR_INVESTIGATION_AND_FINALIZATION':
                    state = 'DEFERRED'
                elif key in getattr(self,'discovery_faults',{}) or n not in observations or n in self.quarantined:
                    state = 'UNAVAILABLE'
                else:
                    state = 'UNEVALUATED_NO_COMPATIBLE_HISTORY'
                structure[n] = {'status':state,'evidence_id':row_id,'families_evaluated':evaluated,
                                'historically_evaluated_families':evaluated+states['STALE'],
                                'family_status_counts':{k:v for k,v in states.items() if v},
                                'source_qualified':bool(row_id or observations.get(n,(None,{}))[1])}
            data = list(structure.values())
            lanes[tf].update(qualified_source_count=sum(row['source_qualified'] for row in data),
                analytical_measurement_count=sum(bool(observations.get(n,(None,{}))[1] or structure[n]['evidence_id']) for n in names),
                chronology_evaluated_count=sum(row['families_evaluated']>0 for row in data),
                historical_chronology_evaluated_count=sum(row['historically_evaluated_families']>0 for row in data),
                all_families_evaluated_count=sum(row['families_evaluated']==9 for row in data),
                structural_status_counts=dict(Counter(row['status'] for row in data)),
                family_status_counts=dict(structural_states))
            # The model receives distribution witnesses for each independent
            # lane. Raw candles and redundant method variants remain on demand.
            def witness(field, reverse=False):
                candidates = ((v[field], n, sid) for n, (sid, v) in meaningful.items() if field in v)
                choice = (max if reverse else min)(candidates, default=None)
                return [choice[2]] if choice else []
            branch = {
                'structure': witness('width16') + witness('tr_fraction', True),
                'quiet': witness('quiet_percentile') or witness('width16'),
                'relative': witness('progress16') + witness('progress16', True),
                'participation': witness('quote_rvol32', True),
                'young': [covered[n] for n, e in exceptions.items() if n in covered
                          and e['reason'] == 'DOCUMENTED_NEW_LISTING_WARMUP'],
            }
            leads = sorted({row['native_symbol'] for row in nom if row['native_symbol'] in covered
                            and set(row['routes']) & {'C_DEVELOPING_BOUNDARY','C_QUIET','C_CONTRARY',
                                                       'C_NEW_LISTING','A_POST_SHOCK_PRECURSOR','C_RELATIVE_EXCEPTION','C_PRICE_SHOCK_GEOMETRY',
                                                       'A_REGISTERED_PRECURSOR','B_SPECIALIST'}})
            summary_id = self.index.add('RESEARCH_SCOPE', '', tf, None,
                {'cutoff': cutoff, 'qualified_symbol_evidence': covered, 'exceptions': exceptions,
                 'participation_unavailable': participation_gaps, 'routes': dict(routes),
                 'witnesses': branch, 'lead_symbols': leads, 'structure':structure}, dependencies=())
            obligations[tf] = {'id': summary_id,
                'representatives': sorted({i for ids in branch.values() for i in ids}),
                'branches': {k: sorted(set(ids)) for k, ids in branch.items()},
                'lead_count': len(leads), 'lead_symbols': leads}
        source_faults = []
        for fault in self.report['source_faults']:
            symbol, tf = fault.get('symbol'), fault.get('timeframe')
            recovered = self.histories.get((symbol, tf))
            if fault.get('phase') == 'targeted_history' and recovered:
                bars, source = recovered
                cutoff = self.report['frozen_cutoffs'].get(tf)
                if (cutoff and len(bars) == source.get('requested_bars') == 300 and utc(bars[-1].end) == utc(cutoff)
                        and utc(source['receipt']['received_at_utc']) <= utc(current)):
                    fault = {**fault, 'resolution': 'EXACT_FROZEN_HISTORY_AVAILABLE',
                             'recovered_cutoff': cutoff, 'history_evidence_id': self._history(symbol, tf, bars, source)}
            source_faults.append(fault)
        return {'eligible_contracts': len(names), 'timeframes': list(lanes),
                'price_coverage': lanes, 'selected_symbol_timeframes': len(selected),
                'acquisition_complete': exact and all(row['qualified'] == len(names) for row in lanes.values()),
                'structure_complete': exact and all(row['all_families_evaluated_count'] == len(names) for row in lanes.values()),
                'assessment_obligations': obligations, 'source_faults': source_faults,
                'identity_quarantine': sorted(self.quarantined)}

    @staticmethod
    def _warmup(field):
        from .core import CORE
        return CORE[field].history

    def _fact(self, fact, *, point_route=None):
        payload = {k: v for k, v in vars(fact).items() if k != 'instrument'}
        previous = self.index.items.get(fact.id)
        if previous:
            symbol = fact.instrument.native_symbol
            same_scope = (previous['symbol'], previous['timeframe']) == (symbol, fact.timeframe)
            same_fact = previous['kind'] == 'FACT' and same_evidence_value(previous['payload'], payload)
            bar_adapter = (previous['kind'] == 'HISTORICAL_BAR' and fact.measurement == 'SELECTED_CLOSED_BAR'
                           and same_evidence_value(previous['payload']['close'], fact.value['close'])
                           and previous['payload']['end'] == fact.window_end)
            if not (same_scope and (same_fact or bar_adapter)):
                raise EvidenceConflict(fact.id, 'FACT', symbol, fact.timeframe, fact.window_end, previous,
                    {'kind':'FACT','symbol':symbol,'timeframe':fact.timeframe,'payload':payload}, producer='_fact')
            return fact.id
        if fact.measurement == 'SELECTED_CLOSED_BAR':
            return fact.id  # The richer immutable closed bar is already indexed.
        numbers = {}
        effective = self.clock()
        usable = fact.usable(as_of=effective, native_symbol=fact.instrument.native_symbol, qualified=True)
        if (type(fact.value) in (int, float, Decimal) and fact.complete
                and usable
                and not fact.source_id.startswith('DECLARED_RESEARCH_SCENARIO:')):
            numbers[fact.measurement] = _number(fact.value, fact.units)
        expiry = (utc(fact.window_end) + timedelta(seconds=fact.max_age_seconds)).isoformat()
        current = (fact.timeframe == 'CURRENT' or fact.measurement in
                   ('BENCHMARK_STRUCTURE', 'CLOSED_LOG_RETURN_16', 'STRUCTURAL_CUTOFF_PRICE', 'CAUSAL_SEQUENCE'))
        if fact.source_id == 'OFFICIAL_BINANCE_TOP_OF_BOOK':
            point_route = 'BOOK'
        return self.index.add('FACT', fact.instrument.native_symbol, fact.timeframe,
                              fact.window_end if current else None,
                              payload, evidence_id=fact.id, numbers=numbers, valid_until=expiry,
                              qualification='QUALIFIED' if usable else
                              'TRIAL' if fact.qualification == 'TRIAL' and fact.complete else 'UNAVAILABLE',
                              available_at=fact.received_at, point_route=point_route)

    def _reference(self, ref):
        return self.index.add('REFERENCE', ref.native_symbol, ref.timeframe, None, asdict(ref),
                              evidence_id=ref.id, valid_until=ref.valid_until,
                              dependencies=(*ref.source_ids, *ref.dependency_ids),
                              qualification='INVALIDATED' if ref.id in self.invalidated_references else 'DESCRIPTIVE',
                              available_at=ref.available_at, producer='_reference')

    def _history(self, symbol, tf, bars, source):
        ids = []
        for bar in bars:
            previous = self.index.items.get(bar.id)
            if previous:
                # The same closed observation can appear in a later response.
                # The HISTORY row retains that response's separate provenance.
                incoming = vars(bar)
                immutable = ('native_symbol','timeframe','open_ms','open','high','low','close',
                             'base_volume','quote_volume','buy_base','buy_quote','trades','volume_units')
                if (previous['kind'] != 'HISTORICAL_BAR'
                        or (previous['symbol'], previous['timeframe']) != (symbol, tf)
                        or any(not same_evidence_value(previous['payload'].get(k), incoming[k]) for k in immutable)):
                    scope = ('kind','symbol','timeframe')
                    stored = {k:previous[k] for k in scope} | {
                        'payload':{k:previous['payload'].get(k) for k in immutable}}
                    attempted = {'kind':'HISTORICAL_BAR','symbol':symbol,'timeframe':tf,
                                 'payload':{k:incoming[k] for k in immutable}}
                    raise EvidenceConflict(bar.id,'HISTORICAL_BAR',symbol,tf,bar.end,stored,attempted,
                                           producer='_history')
                ids.append(bar.id)
                continue
            units = {'open': 'USDT_PER_BASE', 'high': 'USDT_PER_BASE', 'low': 'USDT_PER_BASE',
                     'close': 'USDT_PER_BASE', 'base_volume': 'BASE', 'quote_volume': 'USDT',
                     'buy_base': 'BASE', 'buy_quote': 'USDT', 'trades': 'COUNT'}
            ids.append(self.index.add('HISTORICAL_BAR', symbol, tf, None,
                {**asdict(bar), 'end': bar.end}, evidence_id=bar.id,
                numbers={key: _number(getattr(bar, key), unit) for key, unit in units.items()},
                qualification='QUALIFIED', available_at=bar.received_at, producer='_history'))
        last = bars[-1]
        numbers = {'close': _number(last.close, 'USDT_PER_BASE'),
                   'candle_range': _number(last.high-last.low, 'USDT_PER_BASE'),
                   'body_size': _number(abs(last.close-last.open), 'USDT_PER_BASE')}
        return self.index.add('HISTORY', symbol, tf, bars[-1].end,
                              {'source': source, 'window_start_ms': bars[0].open_ms,
                               'window_end': bars[-1].end, 'bars': len(bars), 'last_close': bars[-1].close}, numbers=numbers, dependencies=ids,
                              nominated=(symbol, tf) in self.nominations, qualification='QUALIFIED',
                              available_at=source['receipt']['received_at_utc'], producer='_history')

    def _methods(self, symbol, tf, cutoff, engine, source, histories, *, history=None):
        from .family_engine import VERSION as family_version
        from .method_engine import VERSION as method_version
        observed_at = self.clock()
        own = histories.get((symbol, tf))
        if history is None and own and utc(own[0][-1].end) == utc(cutoff):
            history = self._history(symbol, tf, *own)
        scope = ({'start_ms': own[0][0].open_ms, 'end': own[0][-1].end, 'bars': len(own[0])}
                 if history else None)
        bench_name = 'ETHUSDT' if symbol == 'BTCUSDT' else 'BTCUSDT'
        bench = histories.get((bench_name, tf))
        benchmark = (self._history(bench_name, tf, *bench) if bench and own
                     and len(bench[0]) == len(own[0]) and utc(bench[0][-1].end) == utc(cutoff) else None)
        ids = []
        history_bars = set(self.index.items[history]['depends_on']) if history else set()
        for kind, entries in (('methods', engine['methods']), ('families', engine['families']),
                              ('shadow', engine['shadow_methods'])):
            qualification_by_version = {}
            for entry in entries:
                method = entry.get('method_id') or entry.get('family') or entry.get('method') or entry.get('id')
                version = (entry.get('version', method_version) if kind == 'methods' else
                           entry.get('formula_version', family_version) if kind == 'families' else entry.get('version'))
                if version not in qualification_by_version:
                    qualification_by_version[version] = self.sources.qualified(
                        symbol,tf,cutoff,field=kind,as_of=observed_at,formula_version=version) if kind!='shadow' else ()
                qualified = qualification_by_version[version]
                component = (kind == 'methods' and method == 'M01' and history is not None
                             and len(own[0]) >= 5 and entry.get('status') == 'COMPUTED')
                qualification = ('QUALIFIED_SOURCE_SCOPE' if method in qualified else
                                 'QUALIFIED_CLOSED_HISTORY_COMPONENT' if component else 'TRIAL')
                refs = [history] if history else []
                if entry.get('reference_id'):
                    refs.append(entry['reference_id'])
                for (name, interval, method_id, _), fact in getattr(self.sources, 'method_observations', {}).items():
                    if (name, interval, method_id) == (symbol, tf, method):
                        refs.append(self._fact(fact))
                inputs = engine['evaluation_inputs_sha256']
                if method == 'M01':
                    inputs = engine['m01_inputs_sha256']
                elif kind == 'families':
                    inputs = engine['family_inputs_sha256'][method]
                entry_info = {'method': method, 'status': entry.get('status', entry.get('state')), 'result': entry,
                              'source_response_sha256': source['source_response_sha256'],
                              'evaluation_window': scope, 'evaluation_inputs_sha256': inputs,
                              'formula_version': version, 'qualification': qualification}
                if component:
                    entry_info['claim_scope'] = 'Confirmed pivots and their ladder in the bound closed window'
                predicate = self._positive_predicate(method,entry,history_bars,cutoff,observed_at)
                if predicate:
                    entry_info['qualification'] = qualification = 'QUALIFIED_CLOSED_STRUCTURAL_PREDICATE'
                    entry_info['claim_scope'], witnesses, root = predicate
                    entry_info['qualified_event_ids'] = [event['id'] for event in witnesses]
                    entry_info['qualified_reference_id'] = root['id']
                    refs.extend([root['id'],*(eid for event in witnesses for eid in event['source_ids'])])
                if method in ('M20','F7'):
                    values = entry.get('details') if method == 'F7' else (entry.get('value') or {}).get('value')
                    anchor_id = (values or {}).get('anchor_reference_id')
                    if anchor_id in self.index.items:
                        refs.append(anchor_id)
                if method in ('M29','M30','F8','F9') and benchmark:
                    refs.append(benchmark)
                evaluation_id = fact_id('METHOD_EVALUATION_V2',symbol,tf,cutoff,method,version,inputs,scope,
                    source['source_response_sha256'],entry.get('reference_id'),qualification,
                    entry.get('evaluation_clock_scope'),sorted(set(refs)))
                # The timeline is a calculated result. Its cited bars must
                # agree on repeats, even if a faulty result changes its citations.
                refs.extend(i for event in entry.get('timeline', ()) for i in event.get('source_ids', ()))
                ids.append(self.index.add('METHOD', symbol, tf, cutoff, entry_info, evidence_id=evaluation_id,
                                          dependencies=refs, nominated=(symbol, tf) in self.nominations,
                                          qualification=('QUALIFIED' if qualification != 'TRIAL' else 'TRIAL')
                                          if entry_info['status'] in ('COMPUTED', 'NO_EVENT_IN_COMPLETE_WINDOW')
                                          else 'UNAVAILABLE', available_at=observed_at, evaluation=True,
                                          valid_until=root['valid_until'] if predicate else None,
                                          producer='_methods'))
        return ids

    def _positive_predicate(self, method, entry, history_bars, cutoff, as_of):
        if not history_bars or entry.get('status')!='COMPUTED':
            return None
        if method=='M02':
            candidates = [((event,), 'First buffered close beyond a preknown comparable swing')
                          for event in (entry.get('value') or {}).get('breaks', ())
                          if event['kind'] in ('BOS','CHOCH_CANDIDATE','SWING_BREAK_UNCLASSIFIED')]
        elif method in STRUCTURAL_PREDICATES and entry.get('stage') not in ('UNKNOWN','INVALIDATED'):
            kinds, scope = STRUCTURAL_PREDICATES[method]
            if method=='F2' and not entry['details'].get('acceptance_verified'):
                return None
            timeline = entry['timeline']
            # A rebreak must establish its own acceptance after the previous failure.
            last_failure=max((i for i,event in enumerate(timeline) if event['stage']=='INVALIDATED'),default=-1)
            events={event['kind']:event for event in timeline[last_failure+1:]}
            candidates = [(tuple(events[k] for k in kinds), scope)] if all(k in events for k in kinds) else []
        else:
            return None
        for events, scope in reversed(candidates):
            root = self.index.items.get(events[0]['reference_id'])
            if (not root or root['kind']!='REFERENCE' or root['qualification']=='INVALIDATED'
                    or not set(root['depends_on']) <= history_bars
                    or not root['depends_on'] or utc(root['valid_until'])<utc(as_of)
                    or utc(root['available_at'])>utc(as_of)):
                continue
            if (all(event['reference_id']==root['id'] and set(event['source_ids']) <= history_bars
                    and utc(root['payload']['known_at'])<=utc(event['occurred_from'])
                    and utc(event['known_at'])<=utc(cutoff) and utc(event['available_at'])<=utc(as_of)
                    for event in events)
                    and all(utc(a['known_at'])<utc(b['known_at']) for a,b in zip(events,events[1:]))):
                if method=='M02':
                    event = events[0]
                    ref = root['payload']
                    bar = self.index.items[event['source_ids'][0]]['payload']
                    side = ref['direction']
                    edge = number(ref['hi' if side==1 else 'lo'])
                    buffer = max(2*number(ref['tick']),Decimal('.15')*number(ref['atr']))
                    if (event['direction']!=side or utc(root['available_at'])>utc(event['occurred_from'])
                            or side*(number(bar['close'])-edge)<=buffer):
                        continue
                return scope, events, root
        return None

    def _card(self, card, as_of, *, history=None):
        from .candidate_review import remaining_room, research_room
        ref = self._reference(card.reference)
        own = [self._fact(self.facts[i]) for i in card.evidence_ids if i in self.facts]
        event_ids = []
        for event in card.events:
            previous = self.index.items.get(event['id'])
            if previous and previous['kind'] == 'EVENT':
                event = {**event, 'available_at':previous['payload']['available_at']}
            event_ids.append(self.index.add('EVENT', card.native_symbol, card.timeframe, None, event,
                evidence_id=event['id'], dependencies=event['source_ids'], producer='_card/event'))
        presentation = {k: v for k, v in vars(card).items()
                        if k not in ('reference', 'events', 'evidence_ids', 'id')}
        formation_facts = [i for i in own if self.facts[i].measurement in ('CAUSAL_SEQUENCE','FAMILY_OBSERVATIONS')]
        deps = (ref, *event_ids, *(card.formation or {}).get('necessary_source_ids', ()), *formation_facts)
        candidate_id = card.id
        if history:
            deps = (*deps, history)
            presentation['structure_id'] = card.id
            candidate_id = fact_id('CANDIDATE_EVALUATION_V2',card.id,card.qualification,sorted(set(deps)))
        cid = self.index.add('CANDIDATE', card.native_symbol, card.timeframe, card.cutoff,
                             {**presentation, 'reference_id': ref, 'event_ids': event_ids},
                             evidence_id=candidate_id, dependencies=deps, evaluation=bool(history),
                             qualification='QUALIFIED' if card.qualification == 'QUALIFIED' else 'TRIAL',
                             valid_until=card.reference.valid_until, nominated=True, producer='_card/candidate')
        room = remaining_room(card, self.facts, self.references, as_of=as_of)
        price = self._room_price(card, as_of)
        side = next(h.direction for h in card.hypotheses if h.family == card.primary_family)
        current_case = not any(h.family == card.primary_family and h.verdict == 'CONTRADICTED'
                               for h in card.hypotheses)
        local = self._structural_room(card, cid, side, as_of, price, scope='LOCAL') if current_case else None
        higher = self._structural_room(card, cid, side, as_of, price, scope='HIGHER_TIMEFRAME') if current_case else None
        if local:
            return [cid, local, *([higher] if higher else []), *own]
        if history and price:
            room = {'status': 'ROOM_UNKNOWN', 'reason': 'NO_COMPATIBLE_ACTIVE_LOCAL_OBSTACLE',
                    'evidence_ids': [price], 'obstacle_scope': 'LOCAL'}
        elif ref not in self.invalidated_references and room.get('reason') in (
                'DECISION_PRICE_NOT_PREKNOWN', 'FRESH_PRICE_OR_FROZEN_DECISION_PRICE_UNAVAILABLE'):
            room = research_room(card, self.facts,
                                 [r for r in self.references if r.id not in self.invalidated_references],
                                 as_of=as_of)
        room_deps = list(room.get('evidence_ids', ()))
        obstacle = next((r for r in self.references if r.id == room.get('first_obstacle_id')), None)
        if obstacle is not None:
            room_deps.append(self._reference(obstacle))
        if room['status'] in ('ROOM_OBSERVED', 'ROOM_EXHAUSTED'):
            numbers = {'gross_room': _number(room['gross_room'], room['units']),
                       'room_fraction': _number(room['room_bps'] / 10000, 'FRACTION')}
        else:
            numbers = {}
        rid = self.index.add('STRUCTURAL_ROOM', card.native_symbol, card.timeframe, card.cutoff,
                             {'candidate_id': cid, 'reference_id': ref, 'direction': side,
                              'family': card.primary_family, 'methods': card.method_ids, **room}, numbers=numbers,
                             qualification='QUALIFIED' if numbers else 'UNAVAILABLE', available_at=as_of,
                             dependencies=(cid, *room_deps), valid_until=card.reference.valid_until, evaluation=True)
        return [cid, rid, *([higher] if higher else []), *[i for i in own if i in self.index.items]]

    def _room_price(self, card, as_of):
        from .candidate_review import _one

        fact = (_one(card, self.facts, 'RESEARCH_PRICE', as_of, 'USDT_PER_BASE')
                or _one(card, self.facts, 'STRUCTURAL_CUTOFF_PRICE', as_of, 'USDT_PER_BASE'))
        return self._fact(fact) if fact else None

    def _higher_structural_room(self, card, candidate_id, side, as_of):
        return self._structural_room(card, candidate_id, side, as_of, self._room_price(card, as_of),
                                     scope='HIGHER_TIMEFRAME')

    def _room_window(self, name, lane, cutoff, as_of):
        from .family_engine import closed_prefix

        candidates = [self.histories.get((name, lane)), self.acquired_histories.get((name, lane))]
        candidates.extend(value for key, value in self.history_answers.items() if key[:2] == (name, lane))
        compatible = []
        for window in candidates:
            if not window:
                continue
            bars, source = window
            if (not bars or (bars[0].native_symbol, bars[0].timeframe) != (name, lane)
                    or utc(source['receipt']['received_at_utc']) > utc(as_of)
                    or not utc(bars[0].end) <= utc(cutoff) <= utc(bars[-1].end)):
                continue
            prefix = closed_prefix(bars, cutoff=cutoff, as_of=as_of)
            if prefix:
                compatible.append((prefix, source))
        return max(compatible, key=lambda window: len(window[0]), default=None)

    def _room_obstacles(self, name, lane, bars, source):
        from .family_engine import balance_references
        from .method_engine import order_blocks
        from .structures import flipped_zone_reference, gap_lifecycle, swing_breaks

        key = (name, lane, bars[0].id, bars[-1].id, source['source_response_sha256'])
        if key not in self.room_references:
            tick = self.members[name].tick_size
            received = source['receipt']['received_at_utc']
            breaks = swing_breaks(bars, tick, as_of=received)
            gaps = gap_lifecycle(bars, tick, as_of=received)
            blocks = order_blocks(bars, tick, as_of=received, breaks=breaks)
            flips = (flipped_zone_reference(row['reference'], row.get('lifecycle', row), bars)
                     for row in (*gaps, *blocks))
            self.room_references[key] = (
                *breaks['references'], *balance_references(bars, tick),
                *(row['reference'] for row in (*gaps, *blocks)), *(ref for ref in flips if ref),
            )
        return self.room_references[key]

    def _structural_room(self, card, candidate_id, side, as_of, price_id, *, scope):
        from .candidate_review import first_opposing_obstacle
        from .structures import Reference, obstacle_state

        direction = {'BULLISH': 1, 'BEARISH': -1}.get(side)
        name, tf = card.native_symbol, card.timeframe
        if not direction or not price_id or card.reference.id in self.invalidated_references:
            return None
        price = self.index.items[price_id]
        point = price['timeframe'] == 'CURRENT'
        field = 'RESEARCH_PRICE' if point else 'STRUCTURAL_CUTOFF_PRICE'
        measurement = price['numbers'].get(field)
        if not measurement or price['symbol'] != name or (not point and
                (price['timeframe'] != tf or utc(price['cutoff']) != utc(card.cutoff))):
            return None
        close = number(measurement['value'], positive=True)
        lanes = tuple(lane for lane in WIDTHS
                      if (WIDTHS[lane] > WIDTHS[tf] if scope == 'HIGHER_TIMEFRAME' else lane == tf))
        windows = {}
        eligible = {}
        for lane in lanes:
            window = self._room_window(name, lane, closed_cutoff(card.cutoff, lane), as_of)
            if not window:
                continue
            bars, source = window
            windows[lane] = window
            available = {bar.id for bar in bars}
            frozen = {r.id: r for r in self.references if (r.native_symbol, r.timeframe) == (name, lane)}
            for ref in self._room_obstacles(name, lane, bars, source):
                previous = self.index.items.get(ref.id)
                if previous and previous['kind'] == 'REFERENCE':
                    ref = Reference(**previous['payload'])
                frozen.setdefault(ref.id, ref)
            for ref in frozen.values():
                if (ref.id in self.invalidated_references or ref.id == card.reference.id
                        or not ref.dependency_ids or not set((*ref.source_ids, *ref.dependency_ids)) <= available
                        or utc(ref.known_at) > utc(bars[-1].end)):
                    continue
                if obstacle_state(ref, bars, direction, as_of=as_of) == 'ACTIVE':
                    eligible[ref.id] = ref

        selected = first_opposing_obstacle(card, eligible.values(), close, direction,
            observed_at=as_of, obstacle_timeframes=lanes, include_entered=True)
        if selected is None:
            return None
        gross, rid, edge, ref = selected
        bars, source = windows[ref.timeframe]
        history = self._history(name, ref.timeframe, bars, source)
        self._reference(ref)
        context = []
        if scope == 'HIGHER_TIMEFRAME':
            other = first_opposing_obstacle(card,
                [r for r in eligible.values() if r.timeframe != ref.timeframe],
                close, direction, observed_at=as_of, obstacle_timeframes=lanes, include_entered=True)
            if other:
                context_ref = other[3]
                context_history = self._history(name, context_ref.timeframe, *windows[context_ref.timeframe])
                context = [{'reference_id': self._reference(context_ref), 'history_id': context_history,
                            'timeframe': context_ref.timeframe, 'level': other[2]}]
        numbers = {'gross_room':_number(gross,'USDT_PER_BASE'),'room_fraction':_number(gross/close,'FRACTION')}
        payload = {'candidate_id':candidate_id,'reference_id':card.reference.id,'family':card.primary_family,
            'direction':side,'methods':card.method_ids,'status':'ROOM_OBSERVED' if gross else 'ROOM_AT_OBSTACLE',
            'first_obstacle_id':rid,'obstacle_scope':scope,'obstacle_timeframe':ref.timeframe,
            'obstacle_cutoff':bars[-1].end,'obstacle_known_at':ref.known_at,'obstacle_available_at':ref.available_at,
            'level':edge,'gross_room':gross,'room_bps':gross/close*10000,'units':'USDT_PER_BASE',
            'reference_price':close,'price_cutoff':price['cutoff'],'price_evidence_id':price_id,
            'price_scope':'CURRENT_POINT' if point else 'LATEST_CLOSED_CUTOFF',
            'obstacle_history_id':history,'additional_obstacles':context}
        dependencies = (candidate_id, rid, price_id, history,
                        *(i for row in context for i in (row['reference_id'], row['history_id'])))
        valid_until = min((stamp for stamp in (ref.valid_until, card.reference.valid_until, price['valid_until'])
                           if stamp), key=utc)
        return self.index.add('STRUCTURAL_ROOM',name,tf,card.cutoff,payload,numbers=numbers,
            dependencies=dependencies,qualification='QUALIFIED',available_at=as_of,
            valid_until=valid_until,evaluation=True,producer='_card/structural_room')

    def _cached_history(self, symbol, tf, start, end):
        key = (symbol, tf, start, end)
        if key in self.history_answers:
            return self.history_answers[key]
        first = int(utc(start).timestamp() * 1000)
        last = int(utc(end).timestamp() * 1000)
        step = WIDTHS[tf] * 1000
        count = (last - first) // step
        windows = [self.histories.get((symbol, tf)), self.acquired_histories.get((symbol, tf))]
        windows.extend(result for scope, result in self.history_answers.items() if scope[:2] == (symbol, tf))
        for window in windows:
            if window is None:
                continue
            bars, source = window
            if not bars or utc(source['receipt']['received_at_utc']) > utc(self.clock()):
                continue
            if (bars[0].native_symbol, bars[0].timeframe) != (symbol, tf):
                raise ContractError('ORACLE_SOURCE_IDENTITY')
            if count > 0 and bars[0].open_ms <= first and last <= bars[-1].end_ms:
                offset = (first - bars[0].open_ms) // step
                subset = bars[offset:offset+count]
                if len(subset) == count and subset[0].open_ms == first and subset[-1].end_ms == last:
                    validate_bars(subset, cutoff=end, require_current=True)
                    # The original transport receipt and its actual request remain intact.
                    # HISTORY records the exact evaluated window separately.
                    result = (subset, source)
                    self.history_answers[key] = result
                    self.history_reuse += 1
                    return result
        return None

    def _load(self, symbol, tf, start, end, remaining):
        cached = self._cached_history(symbol, tf, start, end)
        if cached is not None:
            return cached
        require(remaining() > 0, 'RESEARCH_SOURCE_TIME_BUDGET')
        key = (symbol, tf, start, end)
        if key in self.history_faults:
            raise ContractError(self.history_faults[key])
        count = int((utc(end) - utc(start)).total_seconds()) // WIDTHS[tf]
        member = self.members[symbol]
        query = Query('OFFICIAL_CLOSED_HISTORY', 'binance_klines', symbol, member.venue,
                      tf, start, end, 'RESEARCH_HISTORY', 'CLOSED_BARS', 'targeted',
                      1, 0, 0, True, True, True, True)
        plan_scope = SimpleNamespace(id=query.key, native_symbol=symbol, venue=member.venue,
                                     timeframe=tf, cutoff=end, window_start=start, material_hash=query.key)
        def read(q):
            bars, source = self.api.klines(member, timeframe=tf, cutoff=end, bars=count)
            validate_bars(bars, cutoff=end, require_current=True)
            receipt = source['receipt']
            require(bars[0].native_symbol == symbol and bars[0].timeframe == tf
                    and source['native_symbol'] == symbol and source['timeframe'] == tf
                    and utc(source['cutoff']) == utc(end) and len(bars) == count
                    and bars[0].open_ms == utc(q.start).timestamp() * 1000 and
                    source['source_response_sha256'] == receipt['response_sha256'],
                    'INSUFFICIENT_HISTORY')
            got = receipt['received_at_utc']
            return Fact(fact_id(q.key, receipt['response_sha256']), member, q.fact, (bars, source),
                        q.units, tf, end, got, got, got, q.source_id, receipt['response_sha256'],
                        'EXACT_REPORTED', True, 'QUALIFIED', self.report['mode'], 86400 * 36500)

        when = self.clock()
        self.planner.budgets['targeted'] = 1
        answers, plans = self.planner.investigate(plan_scope,
            [Question(query.fact, 0, query.units, ('RETAIN', 'REVISE'))], [query],
            {}, as_of=when, adapters={(query.source_id, query.operation): read},
            max_steps=1, answer_clock=self.clock)
        if not answers:
            last = self.planner.audit[-1] if self.planner.audit else {}
            reason = last.get('reason') or plans[0]['status']
            if reason in {'STALE_OR_INCOMPLETE_BAR_TAIL','INSUFFICIENT_HISTORY'}:
                self.history_faults[key] = reason
            raise ContractError(reason)
        result = next(iter(answers.values())).value
        self.history_answers[symbol, tf, start, end] = result
        return result

    @contextmanager
    def _investigation_writes(self):
        # The research loop is a single writer. Only this question's new rows
        # are staged. Validated source caches and transport receipts are audit
        # state; evidence, derived facts and point-answer IDs are published together.
        index = self.index.items
        references = getattr(self, 'references', None)
        # Historical replay adapters can supply only an evidence index.
        mappings = {name:getattr(self,name) for name in ('facts','point_answers') if hasattr(self,name)}
        staged_index = ChainMap({}, index)
        staged = {name:ChainMap({}, values) for name,values in mappings.items()}
        self.index.items = staged_index
        for name,values in staged.items():
            setattr(self,name,values)
        try:
            yield
        except BaseException:
            if references is not None:
                self.references = references
            raise
        else:
            index.update(staged_index.maps[0])
            for name,values in mappings.items():
                values.update(staged[name].maps[0])
        finally:
            self.index.items = index
            for name,values in mappings.items():
                setattr(self,name,values)

    def investigate(self, raw, index, *, remaining):
        required = {'id', 'operation', 'symbol', 'timeframe', 'question', 'changes'}
        require(isinstance(raw, dict) and required <= set(raw) <= required | {'method','essential','start','end','formula'}
                and type(raw.get('essential', True)) is bool and
                all(isinstance(raw[k], str) and raw[k].strip() for k in required - {'changes'})
                and isinstance(raw['changes'], list)
                and all(isinstance(v, str) and v.strip() for v in raw['changes'])
                and len(set(raw['changes'])) >= 2, 'RESEARCH_QUESTION_CONTRACT')
        n, tf, operation, method = (raw['symbol'],raw['timeframe'],raw['operation'],raw.get('method'))
        formula = operation in ('FORMULA_EVALUATE','FORMULA_SCREEN')
        broad = operation == 'FORMULA_SCREEN' and n == 'ALL'
        require((broad or n in self.members and n not in self.quarantined) and tf in WIDTHS,
                'RESEARCH_QUESTION_SCOPE')
        require(('formula' in raw) == formula, 'FORMULA_ARGUMENTS_REQUIRED')
        require(operation in ('CLOSED_HISTORY','HISTORICAL_RANGE','METHODS','SPECIALIST_EVIDENCE',
                              'SPECIALIST_POINT','BAR_FLOW','ANCHORED_VALUE','RELATIVE_STRENGTH',
                              'FORMULA_EVALUATE','FORMULA_SCREEN'),
                'RESEARCH_OPERATION_UNAUTHORIZED')
        from .engine_capabilities import FAMILY_PATHS, METHOD_PATHS
        point = operation == 'SPECIALIST_POINT'
        if point:
            require(method in POINT_METHODS and not {'start','end'} & raw.keys(),
                    'RESEARCH_POINT_SCOPE_REQUIRED')
            start = end = None
        elif formula:
            require(not {'method','start'} & raw.keys(), 'FORMULA_SCOPE_REQUIRED')
            start = None
            end = closed_cutoff(self.clock(), tf)
            require('end' not in raw or isinstance(raw['end'], str) and utc(raw['end']) == utc(end),
                    'FORMULA_CURRENT_CUTOFF_REQUIRED')
            options = self._formula_options(operation, raw['formula'])
        else:
            require(all(isinstance(raw.get(k), str) for k in ('start','end')), 'RESEARCH_QUESTION_WINDOW')
            before, until, now = utc(raw['start']), utc(raw['end']), utc(self.clock())
            width = WIDTHS[tf]
            require(before < until <= utc(closed_cutoff(now.isoformat(), tf))
                    and before.timestamp() % width == until.timestamp() % width == 0
                    and (until - before).total_seconds() <= 300 * width, 'RESEARCH_QUESTION_WINDOW')
            require(method is None and operation != 'SPECIALIST_EVIDENCE' or
                    operation in ('METHODS','SPECIALIST_EVIDENCE') and isinstance(method,str)
                    and method in {*METHOD_PATHS,*FAMILY_PATHS,'M32','M33'}, 'RESEARCH_METHOD_UNSUPPORTED')
            start, end = before.isoformat(), until.isoformat()
        scope_view = {'symbol':n,'timeframe':tf,'start':start,'end':end,'operation':operation,'method':method,
                      'temporal_scope':'POINT' if point else 'CLOSED_CURRENT' if formula else 'CLOSED_WINDOW'}
        semantic = (n, tf, start, end, operation, fact_id(options) if formula else method)
        answer = None if point else self.answers.get(semantic)
        if answer is None:
            try:
                with self._investigation_writes():
                    if formula:
                        ids = self._formula(n, tf, end, operation, options, remaining)
                    elif point:
                        ids = self._point(n, tf, method, remaining)
                    else:
                        ids = self._answer(n, tf, start, end, operation, method, remaining)
                    answer = {'status':'ANSWERED', 'evidence_ids':ids}
                    if operation == 'FORMULA_SCREEN' and self.index.items[ids[0]]['qualification'] == 'UNAVAILABLE':
                        failures = self.index.items[ids[0]]['payload']['coverage_gaps']
                        first_failure = next((value for value in failures.values() if value != 'NOT_DISPATCHED'),
                                             'BASIS_FORMULA_UNAVAILABLE')
                        answer.update(status='UNANSWERED',reason=first_failure)
            except (ContractError, OSError, ArithmeticError, KeyError, TypeError, ValueError) as error:
                if isinstance(error, EvidenceConflict):
                    category = 'ISOLATED_EVIDENCE_CONFLICT'
                elif isinstance(error, ArithmeticError):
                    category = 'CALCULATION_UNAVAILABLE'
                elif str(error) in TERMINAL_RESEARCH_CODES:
                    raise
                elif isinstance(error, (ContractError, OSError)) or formula:
                    category = 'SOURCE_ACCESS'
                else:
                    raise
                diagnostic = failure_diagnostic(error, category, 'targeted_investigation',
                    evaluation_scope={'operation':operation,'symbol':n,'timeframe':tf,'start':start,'end':end,
                                      'method':method,'formula_sha256':fact_id(options) if formula else None})
                reason = ('RESEARCH_CALCULATION_UNAVAILABLE' if category == 'CALCULATION_UNAVAILABLE'
                          else diagnostic.get('contract_code', safe_error(error)))
                answer = {'status':'UNANSWERED','reason':reason,'failure_diagnostic':diagnostic,'evidence_ids':[]}
            if not point and ('failure_diagnostic' not in answer
                              or answer['failure_diagnostic']['category'] == 'SOURCE_ACCESS'):
                self.answers[semantic] = answer
        if 'failure_diagnostic' in answer:
            qid = raw['id']
            answer = {**answer, 'failure_diagnostic': {**answer['failure_diagnostic'],
                'investigation_id':qid if re.fullmatch(r'[A-Za-z0-9_.:-]{1,120}',qid) else fact_id(qid)}}
        return {'question_id':raw['id'], 'question_sha256':fact_id(raw),
                'question':raw['question'], 'decision_effects':raw['changes'],
                'essential':raw.get('essential', True),
                'scope':scope_view,
                **answer}

    @staticmethod
    def _formula_options(operation, raw):
        def operand(value):
            require(isinstance(value, dict) and {'expression','units','minimum_bars'} <= set(value)
                    <= {'expression','units','minimum_bars','parameters'}, 'FORMULA_ARGUMENTS_REQUIRED')
            expression, units, minimum = (value[k] for k in ('expression','units','minimum_bars'))
            params = value.get('parameters', {})
            require(isinstance(expression, str) and 0 < len(expression.strip()) <= 16_384
                    and isinstance(units, str) and 0 < len(units.strip()) <= 80
                    and type(minimum) is int and 1 <= minimum <= 1500
                    and isinstance(params, dict) and len(params) <= 64 and all(
                        k.isascii() and k.isidentifier() and type(v) in (int, float) for k, v in params.items()),
                    'FORMULA_ARGUMENTS_REQUIRED')
            for value in params.values():
                number(value)
            return {'expression':expression,'units':units,'minimum_bars':minimum,'parameters':params}

        if operation == 'FORMULA_EVALUATE':
            return operand(raw)
        require(isinstance(raw, dict) and 'rules' in raw and set(raw) <= {'rules','logic','lookback'}
                and isinstance(raw['rules'], list) and raw['rules'], 'FORMULA_ARGUMENTS_REQUIRED')
        logic, lookback = raw.get('logic','all'), raw.get('lookback',300)
        require(logic in ('all','any') and lookback in (300,500,1000,1500)
                and len(encode(raw).encode()) <= 32_768, 'FORMULA_ARGUMENTS_REQUIRED')
        rules = []
        for rule in raw['rules']:
            require(isinstance(rule, dict) and set(rule) == {'formula','operator','threshold'}
                    and rule['operator'] in ('above','atOrAbove','below','atOrBelow','equal','notEqual')
                    and type(rule['threshold']) in (int, float), 'FORMULA_ARGUMENTS_REQUIRED')
            number(rule['threshold'])
            rules.append({**rule,'formula':operand(rule['formula'])})
        return {'rules':rules,'logic':logic,'lookback':lookback}

    def _formula(self, n, tf, cutoff, operation, options, remaining):
        require(hasattr(self.client, 'explore'), 'BASIS_FORMULA_UNAVAILABLE')
        source = {'exchange':'binance','market':'futures','timeframe':tf}

        def call(name, request):
            require(remaining() > 1, 'RESEARCH_SOURCE_TIME_BUDGET')
            self.formula_budget.acquire()
            result = self.client.explore(name, {**source, **request})
            receipt = self.client.http.receipts[-1]
            self.formula_budget.record(receipt)
            require(all(result.get(k) == v for k,v in source.items()), 'FORMULA_SCOPE_MISMATCH')
            require(utc(receipt['received_at_utc']) >= utc(cutoff), 'FORMULA_CUTOFF_MISMATCH')
            return result, {'provider':'basis','response_sha256':receipt['response_sha256'],
                            'schema_sha256':fact_id(self.client.tools[name]['inputSchema']),
                            'received_at':receipt['received_at_utc'],'response_bytes':receipt['response_bytes'],
                            'elapsed_ms':receipt['elapsed_ms']}

        if operation == 'FORMULA_EVALUATE':
            return self._formula_value(n, tf, cutoff, options, call)
        return self._formula_screen(n, tf, cutoff, options, call)

    def _formula_value(self, n, tf, cutoff, options, call):
        request = {'symbol':n,'expression':options['expression'],'reduce':'tail','includeForming':False}
        if options['parameters']:
            request['parameters'] = options['parameters']
        result, receipt = call('formula_evaluate', request)
        require(result.get('symbol') == n and result.get('expression', options['expression']) == options['expression']
                and result.get('parameters', options['parameters']) == options['parameters'], 'FORMULA_SCOPE_MISMATCH')
        bars = result.get('bars')
        require(type(bars) is int and options['minimum_bars'] <= bars, 'INSUFFICIENT_HISTORY')
        times, tail = result.get('tailTimes'), result.get('tail')
        require(isinstance(times,list) and isinstance(tail,list) and 0 < len(times) == len(tail) <= bars
                and all(type(t) is int and t >= 0 and t % WIDTHS[tf] == 0 for t in times)
                and all(b-a == WIDTHS[tf] for a,b in zip(times,times[1:])), 'FORMULA_HISTORY_UNATTESTED')
        require(utc(iso_seconds(times[-1]+WIDTHS[tf])) == utc(cutoff), 'FORMULA_CUTOFF_MISMATCH')
        require(tail[-1] is not None, 'FORMULA_VALUE_UNAVAILABLE')
        sample = [number(value) if value is not None else None for value in tail]
        payload = {'formula':options,'formula_sha256':fact_id(options),'provider_receipt':receipt,
                   'reported_input_bars':bars,'tail_open_seconds':times,'tail':sample,
                   'value':sample[-1],'unit_status':'RESEARCHER_DECLARED','history_status':'PROVIDER_REPORTED'}
        numbers, dependencies = self._verify_known_formula(n, tf, cutoff, options, bars, sample[-1], payload)
        return [self.index.add('FORMULA_VALUE', n, tf, cutoff, payload, numbers=numbers,
                              dependencies=dependencies, qualification='QUALIFIED' if numbers else 'PROVIDER_REPORTED',
                              available_at=receipt['received_at'], evaluation=True)]

    def _verify_known_formula(self, n, tf, cutoff, options, count, actual, payload):
        from .analytical_probe import independent_column
        from .pack_contracts import CORE_COLUMNS, OPTIONAL_COLUMNS, VERSION
        if options['parameters']:
            return {}, ()
        column = next((c for c in (*CORE_COLUMNS,*OPTIONAL_COLUMNS) if c.expression == options['expression']
                       and c.units == options['units'] and max(c.history, options['minimum_bars']) <= count), None)
        if not column:
            return {}, ()
        # ATR and ATR-based displacement depend on the provider's seed history.
        # Finite windows can be checked with just the bars used by the formula.
        needed = count if column.id in {'atr14','displacement'} else max(column.history,options['minimum_bars'])
        if needed > 300:
            return {}, ()
        start = (utc(cutoff)-timedelta(seconds=needed*WIDTHS[tf])).isoformat()
        history = self._cached_history(n, tf, start, cutoff)
        if not history:
            return {}, ()
        expected = independent_column(column.id,history[0])
        tolerance = max(Decimal('1e-10'),abs(actual)*Decimal('1e-10'))
        passed = expected is not None and abs(actual-expected) <= tolerance
        payload['independent_check'] = {'version':VERSION,'measurement':column.id,'expected':expected,
                                       'tolerance':tolerance,'passed':passed}
        if passed and column.encoding == 'POSITIVE_MINUS_ONE':
            expected = expected-1 if expected > 0 else None
        if passed and expected is not None:
            payload['unit_status'] = 'INDEPENDENTLY_VERIFIED_MEASUREMENT'
        return ({column.id:_number(expected,column.units)} if passed and expected is not None else {},
                (self._history(n,tf,*history),))

    def _formula_screen(self, n, tf, cutoff, options, call):
        rules = [{'left':{'kind':'formula','expression':r['formula']['expression'],
                          **({'parameters':r['formula']['parameters']} if r['formula']['parameters'] else {})},
                  'operator':r['operator'],'right':r['threshold']} for r in options['rules']]
        names = sorted(set(self.members)-self.quarantined) if n == 'ALL' else [n]
        matches, unavailable, receipts, ids = [], {}, [], []
        for names_part in partitions(names, size=self.config['external_discovery']['partition_size']):
            request = {'quote':'USDT','manualSymbols':list(names_part),'universeSize':20 if len(names_part)<=20 else 50,
                       'lookback':options['lookback'],'logic':options['logic'],'limit':60,'rules':rules}
            try:
                result, receipt = call('screener_run', request)
                rows, failed = self._screen_formula_rows(names_part, tf, cutoff, options, rules, result, receipt)
            except (ContractError, OSError, KeyError, TypeError, ValueError) as error:
                if str(error) in TERMINAL_RESEARCH_CODES:
                    raise
                diagnostic = failure_diagnostic(error, 'SOURCE_ACCESS', 'formula_screen')
                code = diagnostic.get('contract_code') or safe_error(error)
                unavailable.update(dict.fromkeys(names_part,code))
                if code in {'HTTP_401','HTTP_403','HTTP_429','HTTP_451','ROUTE_DISABLED',
                            'REQUEST_BUDGET_EXHAUSTED','RESEARCH_SOURCE_TIME_BUDGET','PROVIDER_BUSY_COOLDOWN',
                            'MCP_TOOL_ERROR','RESEARCH_TOOL_NOT_ALLOWED','TOOL_ARGUMENT_SCHEMA',
                            'RESPONSE_BYTE_BUDGET_EXHAUSTED'}:
                    break
                continue
            receipts.append(receipt)
            unavailable.update(failed)
            for name, readings, history_status in rows:
                matches.append(name)
                ids.append(self.index.add('FORMULA_MATCH', name, tf, cutoff,
                    {'formula_sha256':fact_id(options),'rules':options['rules'],'readings':readings,
                     'input_history_status':history_status,'unit_status':'RESEARCHER_DECLARED','provider_receipt':receipt},
                    qualification='PROVIDER_REPORTED',available_at=receipt['received_at'],evaluation=True))
        for name in names:
            if name not in matches and name not in unavailable:
                unavailable[name] = 'NOT_DISPATCHED'
        scope = self.index.add('FORMULA_SCREEN', '' if n=='ALL' else n, tf, cutoff,
            {'formula':options,'formula_sha256':fact_id(options),'requested_contracts':len(names),
             'reported_matches':matches,'coverage_gaps':unavailable,'provider_receipts':receipts,
             'limitation':'Missing rows do not establish nonmatches. Match predicates are provider-reported.'},
            dependencies=ids,qualification='PROVIDER_REPORTED' if receipts else 'UNAVAILABLE',evaluation=True)
        return [scope, *ids]

    @staticmethod
    def _screen_formula_rows(names, tf, cutoff, options, expected, result, receipt):
        rules = result.get('rules')
        require(isinstance(rules,list) and len(rules)==len(expected)
                and result.get('lookback',options['lookback']) == options['lookback']
                and result.get('logic',options['logic']) == options['logic'], 'FORMULA_SCOPE_MISMATCH')
        for want, got in zip(expected,rules):
            require(got['left']['kind'] == 'formula' and got['left']['expression'] == want['left']['expression']
                    and got['left'].get('parameters',{}) == want['left'].get('parameters',{})
                    and got['operator'] == want['operator'] and got['right']['kind'] == 'constant'
                    and number(got['right']['value']) == number(want['right'])
                    and isinstance(got['id'],str) and got['id'], 'FORMULA_SCOPE_MISMATCH')
        require(len({r['id'] for r in rules})==len(rules), 'FORMULA_SCOPE_MISMATCH')
        status = screen_receipt(names,result,timeframe=tf,metadata={
            'received_at_utc':receipt['received_at'],'response_sha256':receipt['response_sha256'],
            'response_bytes':receipt['response_bytes'],'elapsed_ms':receipt['elapsed_ms']})
        rows, failed = [], dict(status.failed_symbols)
        selected = set(status.evaluated_symbols)
        minimum = max(r['formula']['minimum_bars'] for r in options['rules'])
        for row in result['results']:
            name = row['symbol']
            if name not in selected:
                continue
            if utc(status.source_cutoffs[name]) != utc(cutoff):
                failed[name] = 'FORMULA_CUTOFF_MISMATCH'
                continue
            count = row.get('closedBars')
            if count is not None and (type(count) is not int or not minimum <= count <= options['lookback']):
                failed[name] = 'INSUFFICIENT_HISTORY'
                continue
            values = row['values']
            if (any(v.get('ruleId')!=r['id'] or type(v.get('matched')) is not bool
                    or number(v['right'])!=number(r['right']['value']) for v,r in zip(values,rules))
                    or not (all if options['logic']=='all' else any)(v['matched'] for v in values)):
                failed[name] = 'FORMULA_RESULT_MISMATCH'
                continue
            rows.append((name,[{'value':number(v['left']),'matched':v['matched']} for v in values],
                         'PROVIDER_REPORTED_COUNT' if count is not None else 'UNATTESTED_PROVIDER_LOOKBACK'))
        return rows, failed

    def _point(self, n, tf, method, remaining, *, force=False):
        require(remaining() > 0, 'RESEARCH_SOURCE_TIME_BUDGET')
        key = (n, 'CURRENT' if method == 'BOOK' else tf, method)
        cached = self.point_answers.get(key)
        as_of = self.clock()
        if cached and not force and all(utc(self.index.items[i]['valid_until']) >= utc(as_of) for i in cached):
            return cached
        from .ai_core import LIVE_SPECIALIST_METHODS, live_specialist_observations
        tool = LIVE_SPECIALIST_METHODS.get(method)
        points = {}
        if self.report['mode'] == 'LIVE' and tool in self.live_scope:
            if force:
                cache = getattr(self.client, '_live_raw_cache', {})
                bench = 'ETHUSDT' if n == 'BTCUSDT' else 'BTCUSDT'
                cache.pop((tool,n,tf,bench) if method == 'M29' else (tool,n,tf), None)
            _, points, _, _, receipts, faults = live_specialist_observations(
                [{'row_id':'scope','method':method,'family':'F8','objective':'CHECK_CURRENT_POINT'}],
                {'scope':{'native_symbol':n,'timeframe':tf,'cutoff':closed_cutoff(as_of,tf)}},
                self.members, client=self.client, as_of=as_of, mode='LIVE', force=force)
            self.report['specialist_observations'].extend(receipts)
            self.report['source_faults'].extend(faults)
        route = f'{method}:{tf}' if method != 'BOOK' else 'BOOK'
        fact = points.get((n,method))
        extra = []
        if not fact or not fact.usable(as_of=self.clock(), native_symbol=n, qualified=True):
            self.point_answers.pop(key, None)
            fact = self._official_point(n, tf, method, remaining, force=force)
            extra = self.point_answers.get(key, [])
        facts = fact if isinstance(fact,list) else [fact]
        result = [self._fact(f, point_route=route) for f in facts
                  if f and f.usable(as_of=self.clock(), native_symbol=n, qualified=True)] + extra
        require(result, 'QUALIFIED_POINT_UNAVAILABLE')
        self.point_answers[key] = result
        return result

    def _official_point(self, n, tf, method, remaining, *, force=False):
        from .economic_sources import depth_snapshot, oi_observation
        member = self.members[n]
        source = 'OFFICIAL_BINANCE_PUBLIC'
        if method == 'M26':
            obs = oi_observation(self.api, member)
            rows = [('NATIVE_OPEN_INTEREST',obs['native_oi'][-1],'NATIVE_REPORTED_OI'),
                    ('OPEN_INTEREST_NOTIONAL',obs['oi_value_usdt'][-1],'USDT')]
            stamp, received, response, age = obs['time'],obs['received'],obs['source_hash'],600
        elif method == 'M25':
            obs = depth_snapshot(self.api, member)
            rows = [('DISPLAYED_DEPTH',obs,'DISPLAYED_PRICE_AND_NATIVE_QUANTITY')]
            stamp, received, response, age = obs['time'],obs['received'],obs['source_hash'],30
        elif method in ('BOOK','M27'):
            require(self.inventory is not None, 'CURRENT_INVENTORY_UNAVAILABLE')
            kind = 'book' if method == 'BOOK' else 'premium'
            obs = self.pulse_points.get((kind, n))
            now = utc(self.clock())
            if (force or not obs or utc(obs['received_at_utc']) > now or
                    now > utc(obs['source_time_utc']) + timedelta(seconds=30)):
                snapshot = self.api.pulse(self.inventory, partial=True, kinds=(kind,))
                self.pulse_points.update({(kind, row['native_symbol']):row for batch in snapshot
                                          for row in batch['observations']})
                obs = next((row for batch in snapshot for row in batch['observations']
                            if row['native_symbol'] == n), None)
            require(obs is not None, 'OFFICIAL_POINT_UNAVAILABLE')
            v = obs['values']
            rows = ([('RESEARCH_PRICE',(v['bid']+v['ask'])/2,'USDT_PER_BASE'),('SPREAD_BPS',v['spread_bps'],'BPS')]
                    if method == 'BOOK' else [('REPORTED_LAST_FUNDING_RATE',v['lastFundingRate'],'FUNDING_RATE_FRACTION'),
                                              ('MARK_PRICE',v['markPrice'],'USDT_PER_BASE')])
            stamp, received, response, age = obs['source_time_utc'],obs['received_at_utc'],obs['source_response_sha256'],30
            if method == 'BOOK':
                source = 'OFFICIAL_BINANCE_TOP_OF_BOOK'
        elif method == 'M29':
            from .measurements import persistent_residual
            end = closed_cutoff(self.clock(), tf)
            start = (utc(end)-timedelta(seconds=36*WIDTHS[tf])).isoformat()
            identity = 'ETHUSDT' if n == 'BTCUSDT' else 'BTCUSDT'
            require(identity in self.members and identity not in self.quarantined, 'BENCHMARK_NOT_ELIGIBLE')
            bars, own = self._load(n,tf,start,end,remaining)
            benchmark, other = self._load(identity,tf,start,end,remaining)
            i = self._history(n,tf,bars,own)
            j = self._history(identity,tf,benchmark,other)
            result = persistent_residual(bars,benchmark)
            observed = self.clock()
            eid = self.index.add('FACT',n,'CURRENT',end,
                {'measurement':'CLOSED_RELATIVE_STRENGTH_SNAPSHOT','benchmark':identity,
                 'analysis_timeframe':tf,'window_start':start,'window_end':end,'value':result},
                dependencies=(i,j), qualification='QUALIFIED', available_at=observed, point_route=f'M29:{tf}',
                valid_until=(utc(end)+timedelta(seconds=WIDTHS[tf])).isoformat(), evaluation=True,
                evidence_id=fact_id('CLOSED_RELATIVE_STRENGTH_SNAPSHOT',n,tf,end,i,j), producer='_official_point')
            self.point_answers[n,tf,'M29'] = [eid]
            return []
        else:
            raise ContractError('OFFICIAL_POINT_UNAVAILABLE')
        facts = [Fact(fact_id(n,m,stamp,response,received),member,m,v,u,'CURRENT',
            stamp,stamp,received,received,source,response,'EXACT_REPORTED',True,'QUALIFIED',
            self.report['mode'],age,cluster='SPECIALIST_POINT') for m,v,u in rows]
        if method == 'M26':
            from .market import milliseconds
            start = milliseconds(obs['times_ms'][0])
            observations = {'native_quantity_change_fraction':obs['native_change_fraction'],
                            'notional_value_change_fraction':obs['oi_value_usdt'][-1]/obs['oi_value_usdt'][0]-1}
            if all(f.usable(as_of=self.clock(), native_symbol=n, qualified=True) for f in facts):
                item = self.index.add('FACT',n,'CURRENT',stamp,
                    {'measurement':'NATIVE_AGGREGATE_OPEN_INTEREST_CHANGE', 'value':observations,
                     'window_start':start,'window_end':stamp,'source':source,'source_response_sha256':response,
                     'receipt':obs['receipt'],'sample_interval_seconds':300,'sample_count':12,
                     'interpretive_scope':obs['fidelity']},
                    numbers={k:_number(v,'FRACTION') for k,v in observations.items()},
                    qualification='QUALIFIED',available_at=received,point_route=f'M26:{tf}',
                    valid_until=(utc(stamp)+timedelta(seconds=age)).isoformat(), producer='_official_point')
                self.point_answers[n,tf,'M26'] = [item]
        return facts

    def _specialist(self, n, tf, start, end, method, remaining):
        matches = []
        for nomination in self.sources.nominations:
            envelope = nomination.get('envelope')
            if (envelope is None or envelope.native_symbol != n or nomination['timeframe'] != tf
                    or nomination['method_id'] != method or utc(envelope.start) != utc(start)
                    or utc(envelope.end) != utc(end)):
                continue
            fact = self.sources.method_observations.get((n, tf, method, nomination['family']))
            if fact and fact.usable(as_of=self.clock(), native_symbol=n, cutoff=end, qualified=True):
                matches.append(self._fact(fact))
        if matches:
            return list(dict.fromkeys(matches))
        from .specialists import ORDERFLOW_TIMEFRAMES, footprint, trade_delta
        require(method in EXECUTED_FLOW_METHODS and remaining() > 0,
                'QUALIFIED_SPECIALIST_INPUT_UNAVAILABLE')
        if (method == 'M22' and 'orderflow_read' in self.live_scope and self.report['mode'] == 'LIVE'
                and tf in ORDERFLOW_TIMEFRAMES
                and (utc(end)-utc(start)).total_seconds() == ORDERFLOW_TIMEFRAMES[tf]):
            from .ai_core import live_specialist_observations
            facts, _, _, _, receipts, faults = live_specialist_observations(
                [{'row_id':'scope','method':method,'family':'F6','objective':'CHECK_EXECUTED_FLOW'}],
                {'scope':{'native_symbol':n,'timeframe':tf,'cutoff':end}},
                self.members,client=self.client,as_of=self.clock(),mode='LIVE')
            ids = [self._fact(f) for f in facts.values() if f.usable(
                as_of=self.clock(),native_symbol=n,qualified=True,cutoff=end)]
            self.report['specialist_observations'].extend(receipts)
            self.report['source_faults'].extend(faults)
            if ids:
                return ids
        require(hasattr(self.api,'executed_aggregates'), 'QUALIFIED_SPECIALIST_INPUT_UNAVAILABLE')
        tape, receipts = self.api.executed_aggregates(self.members[n],start=start,end=end,remaining=remaining)
        bars, official = self._load(n,tf,start,end,remaining)
        if (sum(t.base for t in tape.trades) != sum(b.base_volume for b in bars)
                or sum(t.base for t in tape.trades if t.aggressor == 'BUY') != sum(b.buy_base for b in bars)):
            raise ContractError('EXECUTED_AGGREGATES_BAR_TOTAL_MISMATCH')
        bar_scope = self._history(n,tf,bars,official)
        if method == 'M22':
            values = footprint(tape,width=tape.tick)
        else:
            values = {k:v for k,v in trade_delta(tape).items() if k not in ('path','scope')}
        return [self.index.add('FACT',n,tf,end,
            {'measurement':'AI_METHOD_'+method,'window_start':start,'window_end':end,'value':values,
             'source':'OFFICIAL_BINANCE_AGGREGATE_TRADES','source_response_sha256':tape.source_hash,
             'source_receipts':receipts,'scope':'COMPLETE_REPORTED_AGGREGATE_PRICE_SIDE_VOLUME'},
            available_at=self.clock(),qualification='QUALIFIED',dependencies=(bar_scope,),evaluation=True)]

    def _answer(self, n, tf, start, end, operation, method, remaining):
        if operation == 'SPECIALIST_EVIDENCE':
            return self._specialist(n, tf, start, end, method, remaining)
        bars, source = self._load(n, tf, start, end, remaining)
        history = self._history(n, tf, bars, source)
        if operation == 'CLOSED_HISTORY':
            return [history]
        if operation == 'HISTORICAL_RANGE':
            value = max(b.high for b in bars) - min(b.low for b in bars)
            return [self.index.add('HISTORY_CALCULATION', n, tf, end,
                    {'calculation': 'MAX_HIGH_MINUS_MIN_LOW', 'start': start, 'end': end},
                    numbers={'range': _number(value, 'USDT_PER_BASE')}, dependencies=(history,), evaluation=True)]
        if operation in ('BAR_FLOW','ANCHORED_VALUE','RELATIVE_STRENGTH'):
            deps = [history]
            numbers = {}
            if operation == 'BAR_FLOW':
                value = {'classification':'CLOSED_BAR_REPORTED_TAKER_AGGRESSOR_AGGREGATES'}
                numbers = {'aggressor_delta_base':_number(sum(2*b.buy_base-b.base_volume for b in bars),'BASE'),
                           'aggressor_delta_quote':_number(sum(2*b.buy_quote-b.quote_volume for b in bars),'USDT')}
            elif operation == 'ANCHORED_VALUE':
                from .numerics import anchored_value
                value = anchored_value(bars,anchor_ms=bars[0].open_ms,anchor_known_at=start)
                require(value['vwap_whole_bars'] is not None,'ANCHORED_VALUE_UNAVAILABLE')
                numbers = {'anchored_vwap':_number(value['vwap_whole_bars'],'USDT_PER_BASE')}
            else:
                from .measurements import persistent_residual
                bench = 'ETHUSDT' if n=='BTCUSDT' else 'BTCUSDT'
                require(bench in self.members and bench not in self.quarantined,'BENCHMARK_NOT_ELIGIBLE')
                other, receipt = self._load(bench,tf,start,end,remaining)
                deps.append(self._history(bench,tf,other,receipt))
                value = {'benchmark':bench,'relative':persistent_residual(bars,other)}
            return [self.index.add('HISTORY_CALCULATION',n,tf,end,
                {'calculation':operation,'start':start,'end':end,'result':value},
                numbers=numbers,dependencies=deps,qualification='QUALIFIED',available_at=self.clock(),
                evaluation=True)]
        analyzed = self._analyze(n, tf, end, bars, source, selection=method, history=history)
        if method:
            require(any(self.index.items[i]['payload']['status'] in ('COMPUTED','NO_EVENT_IN_COMPLETE_WINDOW')
                        for i in analyzed), 'RESEARCH_METHOD_UNAVAILABLE')
        return [history, *analyzed]

    def _analyze(self, n, tf, cutoff, bars, source, *, selection=None, history=None):
        from .admission_facts import attach
        from .candidate_review import boundary_card, formation_cards
        from .family_engine import qualified_families
        from .structures import boundary_events, swing_references

        now = self.clock()
        member = self.members[n]
        frozen = {r.id:r for r in self.references if (r.native_symbol, r.timeframe) == (n, tf)}
        ref_by_id = {key:r for key,r in frozen.items()
                     if utc(r.valid_until) >= utc(now) and utc(r.available_at) <= utc(now)}
        for ref in swing_references(bars, member.tick_size, as_of=now):
            ref_by_id.setdefault(ref.id, frozen.get(ref.id, ref))
        refs = list(ref_by_id.values())
        for ref in refs:
            self._reference(ref)
        bench_name = 'ETHUSDT' if n == 'BTCUSDT' else 'BTCUSDT'
        bench = (self._cached_history(bench_name, tf, iso_seconds(bars[0].open_ms // 1000), cutoff)
                 if selection in (None,'F8','F9','M29') else None)
        benchmark = bench[0] if bench else None
        inputs = self.sources.inputs_for(n, tf, cutoff, now) if selection != 'M01' else {}
        bundle = analyze_selected(bars, member.tick_size, cutoff=cutoff, as_of=now, benchmark=benchmark,
                                  references=refs, inputs=inputs, selection=selection,
                                  current_episodes=self.report['mode'] == 'LIVE')
        evaluation_histories = {(n, tf): (bars, source)}
        if bench:
            evaluation_histories[bench_name, tf] = bench
        history = history or self._history(n, tf, bars, source)
        if selection is None or selection in STRUCTURAL_PREDICATES or selection=='M01':
            from .structures import Reference
            for entry in (*bundle['families'], *bundle.get('reference_candidates', ())):
                if entry['reference'] and entry['reference_id'] not in ref_by_id:
                    derived = frozen.get(entry['reference_id']) or Reference(**entry['reference'])
                    ref_by_id[derived.id] = derived
                    self._reference(derived)
            self.references = tuple({r.id:r for r in (*ref_by_id.values(), *self.references)}.values())
        if selection:
            return self._methods(n, tf, cutoff, bundle, source, evaluation_histories, history=history)

        ids = self._methods(n, tf, cutoff, bundle, source, evaluation_histories, history=history)
        for b in bars:
            if b.id not in self.facts:
                index_bar = self.index.items[b.id]['payload']
                self.facts[b.id] = Fact(b.id, member, 'SELECTED_CLOSED_BAR', {'close': b.close},
                    'USDT_PER_BASE', tf, b.end, b.end, index_bar['available_at'] or index_bar['received_at'],
                    index_bar['received_at'],'OFFICIAL_BINANCE_SELECTED',index_bar['source_hash'],
                    'EXACT_REPORTED',True,'QUALIFIED',self.report['mode'],300 * WIDTHS[tf])
            self._fact(self.facts[b.id])
        new_cards, new_refs, _ = formation_cards(bundle, member, self.facts, cutoff=cutoff,
            as_of=now, mode=self.report['mode'],
            qualified_families=qualified_families(self.sources, n, tf, cutoff, as_of=now),
            origins=('AI_RESEARCH_INQUIRY',), freeze=lambda r: ref_by_id.get(r.id, frozen.get(r.id, r)))
        self.references = tuple({r.id:r for r in (*refs, *new_refs, *self.references)}.values())
        # Only a legacy boundary card uses the legacy boundary reducer. Formal
        # cards are regenerated by their own selected family/method engine.
        for old in self.cards:
            if (old.native_symbol, old.timeframe) != (n, tf) or old.formation is not None \
                    or old.reference.id not in ref_by_id or utc(old.cutoff) == utc(cutoff):
                continue
            result = boundary_events(old.reference, bars, as_of=now)
            if not result['events']:
                continue
            provenance = fact_id('BOUNDARY_SEQUENCE_V2',old.reference.id,cutoff,
                                 bundle['evaluation_inputs_sha256'],source['source_response_sha256'])
            got = source['receipt']['received_at_utc']
            register_fact(self.facts,Fact(provenance,member,'CAUSAL_SEQUENCE',True,'BOOLEAN',
                tf,cutoff,got,got,got,'OFFICIAL_CLOSED_HISTORY',source['source_response_sha256'],
                'SYNCHRONIZED_REMOTE_RECONSTRUCTION',True,'TRIAL',self.report['mode'],2 * WIDTHS[tf]),
                producer='_analyze/boundary')
            new_cards.append(boundary_card(old.reference, result, cutoff=cutoff, evidence_ids=(provenance,),
                primary_family=old.primary_family, origins=old.origins, qualification='TRIAL',
                mode=self.report['mode']))
        for card in new_cards:
            attached, _ = attach(card, self.facts, self.references, bars, member, source, None,
                                 self.config['session55']['economics'], as_of=now)
            from .contracts import Instrument
            carried = []
            for witness in self.report['consumed_obstacles']:
                if (witness['candidate_reference_id'] != card.reference.id
                        or witness['event_window_start'] != card.window_start
                        or witness['identity_hash'] !=
                        self.report['inventory']['identity_hashes'].get(n)):
                    continue
                raw = witness['fact']
                register_fact(self.facts,Fact(**{**raw,'instrument':Instrument(**raw['instrument'])}),
                              producer='_analyze/carried_obstacle')
                carried.append(raw['id'])
            card = replace(card, evidence_ids=tuple(dict.fromkeys((*attached, *carried))))
            ids.extend(self._card(card, now, history=history))
        return ids

    def _refresh_rooms(self, rows, bars, source, history, remaining, *, point_rooms):
        from types import SimpleNamespace
        from .structures import Reference, obstacle_state

        rows = {row['id']: row for row in rows}
        initial = {row['payload']['candidate_id'] for row in rows.values()}
        point_candidates = {rows[i]['payload']['candidate_id'] for i in point_rooms if i in rows}
        for row in self.index.items.values():
            if (row['kind'] == 'STRUCTURAL_ROOM' and row['qualification'] == 'QUALIFIED'
                    and row['payload']['candidate_id'] in initial):
                rows[row['id']] = row
        seen = {}
        rechecks = []
        output = []
        cutoff = bars[-1].end
        name, tf = bars[-1].native_symbol, bars[-1].timeframe
        for row in rows.values():
            room = row['payload']
            prior_candidate = room['candidate_id']
            candidate = self.index.items[prior_candidate]
            original = self.index.items[candidate['payload']['reference_id']]
            obstacle = self.index.items.get(room.get('first_obstacle_id'))
            if not obstacle:
                continue
            ref = Reference(**original['payload'])
            target = Reference(**obstacle['payload'])
            lane = target.timeframe
            end = closed_cutoff(cutoff, lane)
            prior_end = room.get('obstacle_cutoff') or row['cutoff']
            old_history = self.index.items.get(room.get('obstacle_history_id'))
            window = self._room_window(name, lane, end, self.clock())
            if old_history and (not window or window[0][0].open_ms > old_history['payload']['window_start_ms']):
                start_ms = max(old_history['payload']['window_start_ms'],
                               int(utc(end).timestamp() * 1000) - 300 * WIDTHS[lane] * 1000)
                try:
                    window = self._load(name, lane, iso_seconds(start_ms // 1000), end, remaining)
                except (ContractError, OSError) as error:
                    if str(error) in TERMINAL_RESEARCH_CODES:
                        raise
            direction = 1 if room['direction'] == 'BULLISH' else -1
            checked = self.clock()
            check = {'prior_room_id': row['id'], 'obstacle_id': target.id,
                     'obstacle_timeframe': lane, 'prior_obstacle_cutoff': prior_end,
                     'obstacle_cutoff': end, 'status': 'UNAVAILABLE'}
            if target.id in self.invalidated_references:
                check['status'] = 'INVALIDATED'
            elif utc(target.valid_until) < utc(checked):
                check['status'] = 'EXPIRED'
            elif window:
                own, receipt = window
                if set((*target.source_ids, *target.dependency_ids)) <= {b.id for b in own}:
                    state = obstacle_state(target, own, direction, as_of=checked)
                    check.update(status=state, history_id=self._history(name, lane, own, receipt),
                                 closed_observations_since_prior=sum(utc(b.end) > utc(prior_end) for b in own))
            rechecks.append(check)

            if prior_candidate not in seen:
                newest = [b for b in bars if utc(b.end) >= utc(candidate['cutoff'])]
                edge = ref.lo if direction == 1 else ref.hi
                if (ref.id in self.invalidated_references or utc(ref.valid_until) < utc(checked)
                        or any(all(direction * (b.close - edge) < -ref.buffer for b in pair)
                               for pair in zip(newest, newest[1:]))):
                    seen[prior_candidate] = None
                else:
                    seen[prior_candidate] = self.index.add('CANDIDATE', name, tf, cutoff,
                        {**candidate['payload'], 'prior_candidate_id': prior_candidate,
                         'historical_dependencies': [prior_candidate], 'assessment': 'ROOM_ONLY'},
                        dependencies=(prior_candidate, ref.id, history), qualification='TRIAL',
                        available_at=checked, valid_until=ref.valid_until, evaluation=True)
            cid = seen[prior_candidate]
            if cid is None:
                check['candidate_status'] = 'INVALIDATED_OR_EXPIRED'
                continue
            card = SimpleNamespace(native_symbol=name, timeframe=tf, cutoff=cutoff, reference=ref,
                primary_family=room['family'], method_ids=room['methods'])
            if room['price_scope'] == 'CURRENT_POINT' or prior_candidate in point_candidates:
                try:
                    points = self._point(name, tf, 'BOOK', remaining)
                    price_id = next((i for i in points if 'RESEARCH_PRICE' in self.index.items[i]['numbers']), None)
                except (ContractError, OSError) as error:
                    if str(error) in TERMINAL_RESEARCH_CODES:
                        raise
                    price_id = None
            else:
                close = bars[-1]
                stamp = source['receipt']['received_at_utc']
                sha = source['source_response_sha256']
                fact = Fact(fact_id('ROOM_REFRESH_CLOSE', close.id, sha, stamp), self.members[name],
                    'STRUCTURAL_CUTOFF_PRICE', close.close, 'USDT_PER_BASE', tf, cutoff, cutoff,
                    stamp, stamp, 'OFFICIAL_BINANCE_SELECTED', sha, 'EXACT_REPORTED', True, 'QUALIFIED',
                    self.report['mode'], 300 * WIDTHS[tf])
                price_id = self._fact(fact)
            current = self._structural_room(card, cid, room['direction'], self.clock(), price_id,
                scope=room.get('obstacle_scope', 'LOCAL'))
            check['current_room_id'] = current
            if current:
                output.extend((cid, current))
        return rechecks, list(dict.fromkeys(output))

    def refresh(self, scope, index, *, remaining, dependencies=()):
        n, tf, cutoff = scope
        if tf == 'CURRENT' and n in self.members and n not in self.quarantined:
            method, _, interval = cutoff.partition(':')
            if method in ('BOOK','M25','M26','M27','M29'):
                try:
                    interval = interval or '1h'
                    prior_ids = {d['id'] for d in dependencies}
                    cached = self.point_answers.get((n, 'CURRENT' if method == 'BOOK' else interval, method), ())
                    ids = self._point(n, interval, method, remaining,
                                      force=not cached or bool(prior_ids.intersection(cached)))
                    return {'status':'ANSWERED','evidence_ids':ids,'scope':'REFRESHED_POINT'}
                except (ContractError, OSError) as error:
                    if str(error) in TERMINAL_RESEARCH_CODES:
                        raise
                    return {'status':'UNANSWERED','reason':safe_error(error),'scope':'POINT'}
        if tf not in WIDTHS or n not in self.members or n in self.quarantined:
            return {'status': 'UNANSWERED', 'reason': 'CURRENT_SOURCE_NOT_AVAILABLE'}
        if utc(cutoff) != utc(closed_cutoff(cutoff, tf)) or utc(cutoff) > utc(closed_cutoff(self.clock(), tf)):
            return {'status': 'UNANSWERED', 'reason': 'CURRENT_CUTOFF_UNAVAILABLE'}
        from .core import CORE, oracle_value

        rows = [index.items[d['id']] for d in dependencies if d['id'] in index.items]
        usable = [r for r in rows if r['qualification'] not in ('UNAVAILABLE', 'INVALIDATED')
                  and r['available_at'] and utc(r['available_at']) <= utc(self.clock())]
        prior = [utc(d['prior_cutoff']) for d in dependencies if d.get('prior_cutoff')]
        # For a broad comparison use its original range as the reference. A
        # standalone scalar only needs its own exact reducer and warm-up.
        comparison_ids = [r['payload'].get('field_ids', {}).get('quote_rvol32')
                          for r in usable if r['kind'] == 'BROAD_SCOPE']
        for fid in dict.fromkeys(comparison_ids):
            row = index.items.get(fid)
            if row and row['qualification'] == 'QUALIFIED' and row['available_at'] and \
                    utc(row['available_at']) <= utc(self.clock()) and row not in usable:
                usable.append(row)
        fields = {r['payload']['measurement'] for r in usable if r['kind'] == 'SCALAR'
                  and r['payload'].get('measurement') in (*BROAD_FIELDS, 'quote_rvol32')}
        if comparison_ids and not any(d.get('direct') and index.items.get(d['id'], {}).get('payload', {}).get(
                'measurement') == 'quiet_percentile' for d in dependencies):
            fields.discard('quiet_percentile')  # The original comparison keeps the dated percentile.
        close_fields = fields | {'close'}
        width = WIDTHS[tf]
        count = max(CORE[field].history for field in close_fields)
        earliest = min(prior, default=utc(cutoff))
        # Include the close before the rollover when it fits in the native window.
        count = min(300, max(count, int((utc(cutoff) - earliest).total_seconds()) // width + 1))
        start = (utc(cutoff) - timedelta(seconds=count * width)).isoformat()
        scope_view = {'symbol': n, 'timeframe': tf, 'start': start, 'end': cutoff,
                      'operation': 'CUTOFF_REFRESH'}
        try:
            bars, source = self._load(n, tf, start, cutoff, remaining)
        except (ContractError, OSError) as error:
            if str(error) in TERMINAL_RESEARCH_CODES:
                raise
            return {'status': 'UNANSWERED', 'reason': safe_error(error), 'scope': scope_view}
        history = self._history(n, tf, bars, source)
        numbers = {}
        for field in sorted(close_fields):
            value = oracle_value(field, bars[-CORE[field].history:])
            if value is not None:
                numbers[field] = _number(value, CORE[field].units)

        changes = []
        for row in usable:
            if row['kind'] != 'SCALAR' or not row['cutoff']:
                continue
            field = row['payload'].get('measurement')
            old = row['numbers'].get(field)
            if old is None or field not in close_fields:
                continue
            change = {'evidence_id': row['id'], 'field': field, 'cutoff': row['cutoff'],
                      'prior_value': old['value']}
            if field in ('prior_high16', 'prior_low16'):
                level = number(old['value'])
                after = [b for b in bars if utc(b.end) > utc(row['cutoff'])]
                change.update(closes_above=sum(b.close > level for b in after),
                              closes_below=sum(b.close < level for b in after),
                              closes_at=sum(b.close == level for b in after))
            changes.append(change)
        reference_cutoffs = {}
        for row in usable:
            payload = row['payload']
            if row['kind'] in ('CANDIDATE', 'STRUCTURAL_ROOM', 'METHOD'):
                for rid in (payload.get('reference_id'), payload.get('result', {}).get('reference_id')):
                    if rid and row['cutoff']:
                        reference_cutoffs.setdefault(rid, set()).add(row['cutoff'])
            if row['kind'] == 'STRUCTURAL_ROOM' and payload.get('first_obstacle_id'):
                reference_cutoffs.setdefault(payload['first_obstacle_id'], set()).add(
                    payload.get('obstacle_cutoff') or row['cutoff'])
        boundaries = []
        for rid, cutoffs in sorted(reference_cutoffs.items()):
            ref = index.items.get(rid)
            if not ref or ref['kind'] != 'REFERENCE' or ref['qualification'] == 'INVALIDATED':
                continue
            if (ref['symbol'], ref['timeframe']) != (n, tf) or utc(ref['available_at']) > utc(self.clock()):
                continue
            low, high = (number(ref['payload'][key]) for key in ('lo', 'hi'))
            reference_cutoff = max(cutoffs, key=utc)
            after = [b for b in bars if utc(b.end) > max(utc(reference_cutoff), utc(ref['payload']['known_at']))]
            above = sum(b.close > high for b in after)
            below = sum(b.close < low for b in after)
            direction = ref['payload']['direction']
            edge = high if direction==1 else low
            buffer = max(2*number(ref['payload']['tick']), Decimal('.15')*number(ref['payload']['atr']))
            signed_closes = [direction*(b.close-edge) for b in after]
            boundaries.append({'evidence_id':rid,'low':low,'high':high,'prior_cutoff':reference_cutoff,
                'closes_above':above,'closes_below':below,'closes_inside':len(after)-above-below,
                'buffered_break_after_prior_cutoff':any(value>buffer for value in signed_closes),
                'reclaimed_after_buffered_break':any(value < -buffer for value in signed_closes[
                    next((i+1 for i,value in enumerate(signed_closes) if value>buffer),len(signed_closes)):]),
                'latest_signed_close_distance':direction*(bars[-1].close-edge),
                'reference_expired':utc(ref['valid_until'])<utc(self.clock())})
        rooms, updated_rooms = self._refresh_rooms(
            [row for row in usable if row['kind'] == 'STRUCTURAL_ROOM'
             and (row['symbol'], row['timeframe']) == (n, tf) and row['payload'].get('first_obstacle_id')],
            bars, source, history, remaining,
            point_rooms={d['id'] for d in dependencies if d.get('reason') == 'ROOM_POINT_EXPIRED'})
        compact_checks = []
        for row in usable:
            if row['kind']!='DISCOVERY' or (row['symbol'],row['timeframe'])!=(n,tf):
                continue
            seen = set()
            after = [bar for bar in bars if utc(bar.end)>utc(row['cutoff'])]
            for witness in row['payload']['families'].values():
                for case in (witness,*witness.get('alternatives',())):
                    reference = case.get('reference')
                    if not reference or reference['id'] in seen:
                        continue
                    seen.add(reference['id'])
                    low, high = number(reference['lo']), number(reference['hi'])
                    compact_checks.append({'discovery_id':row['id'],'reference_id':reference['id'],
                        'closes_above':sum(bar.close>high for bar in after),
                        'closes_below':sum(bar.close<low for bar in after),
                        'updated_closed_bars':len(after),'reference_expired':utc(reference['valid_until'])<utc(self.clock())})
        anchors = [r['evidence_id'] for r in (*changes, *boundaries)] + [r['discovery_id'] for r in compact_checks]
        anchors.extend(row['prior_room_id'] for row in rooms)
        checked_histories = [row['history_id'] for row in rooms if 'history_id' in row]
        result = index.add('HISTORY_CALCULATION', n, tf, cutoff,
            {'calculation': 'CUTOFF_REFRESH', 'prior_cutoffs': sorted({d.isoformat() for d in prior}),
             'history_id': history, 'prior_comparisons': changes, 'reference_checks': boundaries, 'bars': len(bars),
             'room_rechecks':rooms,'trial_reference_rechecks':compact_checks,
             'historical_dependencies': anchors, 'window_start': start,
             'limitation': 'Closed price and requested local measurements. Reassess the original hypothesis. '
                           'Method, formula and specialist claims require their own evidence if still material.'},
            numbers=numbers, dependencies=(history, *anchors, *checked_histories), qualification='QUALIFIED',
            available_at=source['receipt']['received_at_utc'], evaluation=True)
        return {'status': 'ANSWERED', 'scope': scope_view, 'evidence_ids': [result, *updated_rooms]}
