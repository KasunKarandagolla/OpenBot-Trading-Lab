"""One evidence-bound conversation over the ordinary market scanner."""
import re
from collections import Counter
from dataclasses import asdict, is_dataclass
from decimal import Decimal, DecimalException
from inspect import Parameter, signature as callable_signature

from .contracts import ContractError, digest, encode, utc
from .observations import WIDTHS
from . import external_context
from .research import EvidenceConflict, TERMINAL_RESEARCH_CODES, fact_id, same_evidence_value
from .screening import closed_cutoff, failure_diagnostic

REQUEST = 'openbot.research-interaction.request.v1'
REPLY = 'openbot.research-interaction.reply.v1'
TIMEFRAMES = ('15m', '1h', '4h')
PACKET_BYTES = 2 * 1024 * 1024  # Filesystem/JSON resource envelope, not model context.
# Initial reserve for source refresh and an AI revision. During that
# reconciliation the final delivery allowance remains protected.
PUBLICATION_RESERVE_SECONDS = 180
DELIVERY_RESERVE_SECONDS = 60
NUMBER = re.compile(r'(?<![A-Za-z0-9_])[+-]?(?:\d+(?:[.,]\d+)*|\.\d+)(?![A-Za-z0-9_])')
MARKER = re.compile(r'\{number:([0-9]+)\}')
MEASUREMENT = re.compile(r'\{number:([A-Za-z0-9_-]{1,128})\.([A-Za-z_][A-Za-z0-9_]{0,127})\}')
FINDING_NARRATIVE = ('structure', 'trigger', 'invalidation', 'rival', 'uncertainty')


def require(condition, reason):
    if not condition:
        raise ContractError(reason)


def wire_size(value):
    return len(encode(value, compact=True).encode())


def interaction_stage(value):
    return isinstance(value, str) and re.fullmatch(r'RESEARCH_[0-9a-f]{32}', value) is not None


def validate_reply(reply, request):
    binding = ('run_id', 'revision', 'request_id', 'material_sha256')
    require(isinstance(reply, dict) and request.get('schema_version') == REQUEST
            and reply.get('schema_version') == REPLY
            and all(isinstance(reply.get(k), str) and reply[k] == request[k] for k in binding)
            and reply.get('trade_authorization') is False, 'RESEARCH_REPLY_BINDING')
    arrays = ('examined', 'inspect', 'investigate', 'findings', 'assessments', 'dispositions')
    require(set(reply) <= {*binding, *arrays, 'schema_version', 'trade_authorization', 'context',
                           'external_context', 'finalize', 'finalization_reason'}
            and all(isinstance(reply.get(k, []), list) for k in arrays)
            and type(reply.get('finalize', False)) is bool
            and ('finalization_reason' not in reply or reply.get('finalize') is True
                 and isinstance(reply['finalization_reason'], str)
                 and 0 < len(reply['finalization_reason'].strip()) <= 1200)
            and (any(reply.get(k) for k in arrays) or 'context' in reply or
                 'external_context' in reply or reply.get('finalize')),
            'RESEARCH_REPLY_CONTRACT')
    return reply


def bind_research_payload(payload, request):
    """Bind substantive content only to the explicitly named active request."""
    require(isinstance(payload,dict) and 'overview' in request
            and payload.get('request_id') == request.get('request_id') == request.get('stage')
            and interaction_stage(request.get('stage'))
            and not set(payload) & {'schema_version','run_id','revision','material_sha256','trade_authorization'},
            'RESEARCH_REPLY_BINDING')
    return validate_reply({**payload, 'schema_version':REPLY, 'run_id':request['run_id'],
                           'revision':request['revision'], 'material_sha256':request['material_sha256'],
                           'trade_authorization':False},request)


class EvidenceReferences:
    """Project exact IDs into short references for one job's existing interface."""

    def __init__(self, run_id):
        self.run_id = run_id
        self.ids = {}

    def show(self, evidence_id):
        ref = 'E' + fact_id(self.run_id, evidence_id)[:12]
        if self.ids.setdefault(ref, evidence_id) != evidence_id:
            self.ids[ref] = None
            return evidence_id
        return ref

    def resolve(self, value):
        if isinstance(value, str) and re.fullmatch(r'E[0-9a-f]{12}', value):
            if value in self.ids and self.ids[value] is None:
                raise ContractError('RESEARCH_REFERENCE_AMBIGUOUS')
            return self.ids.get(value, value)
        return value

    def bind(self, row):
        if not isinstance(row, dict):
            return row
        fields = {'evidence_id', 'room_evidence_id', 'higher_room_evidence_id', 'candidate_evidence_id', 'after', 'within'}
        lists = {'ids', 'evidence_ids', 'support', 'contradiction', 'historical', 'reuse'}
        return {k: self.resolve(v) if k in fields else
                   [self.resolve(i) for i in v] if k in lists and isinstance(v, list) else
                   [self.bind(i) for i in v] if k == 'facts' and isinstance(v, list) else
                   self.bind(v) if k in ('scenario', 'basis') else v for k, v in row.items()}


class EvidenceIndex:
    def __init__(self):
        self.items = {}

    def add(self, kind, symbol, timeframe, cutoff, payload, *, evidence_id=None,
            numbers=None, dependencies=(), nominated=False, valid_until=None,
            qualification=None, available_at=None, point_route=None, evaluation=False,
            producer='EvidenceIndex.add'):
        dependencies = sorted(set(dependencies))
        identity = (kind, symbol, timeframe, cutoff, payload)
        if evaluation:
            identity += (dependencies, numbers, qualification, valid_until)
        evidence_id = evidence_id or fact_id(*identity)
        item = {'id': evidence_id, 'kind': kind, 'symbol': symbol, 'timeframe': timeframe,
                'cutoff': cutoff, 'payload': payload, 'numbers': numbers or {},
                'depends_on': dependencies, 'nominated': nominated,
                'valid_until': valid_until, 'qualification': qualification or ('QUALIFIED' if numbers else 'DESCRIPTIVE'),
                'available_at': available_at, 'point_route': point_route}
        previous = self.items.get(evidence_id)
        if previous is None:
            self.items[evidence_id] = item
        else:
            if evaluation:
                # New read times alone do not create new analytical evidence.
                item['available_at'] = previous['available_at']
            if not same_evidence_value(previous, item):
                raise EvidenceConflict(evidence_id, kind, symbol, timeframe, cutoff,
                                       previous, item, producer=producer)
        return evidence_id

    def inspect(self, question, capacity, *, references=None):
        require(isinstance(question, dict) and
                set(question) <= {'ids', 'symbol', 'timeframe', 'kind', 'nominated',
                                  'after', 'page_bytes', 'within'}, 'RESEARCH_INSPECT_CONTRACT')
        ids = question.get('ids')
        size = question.get('page_bytes', 12_000)
        require(type(size) is int and 0 < size <= PACKET_BYTES, 'RESEARCH_PAGE_CAPACITY')
        if ids is not None:
            require(isinstance(ids, list) and all(isinstance(v, str) and v in self.items for v in ids),
                    'RESEARCH_EVIDENCE_UNKNOWN')
        within = question.get('within')
        if within is not None:
            require(isinstance(within, str) and within in self.items, 'RESEARCH_EVIDENCE_UNKNOWN')
            scoped = set(self.items[within]['depends_on'])
            ids = [i for i in (self.items[within]['depends_on'] if ids is None else ids) if i in scoped]
        filters = {k: v for k, v in question.items() if k in ('symbol', 'timeframe', 'kind', 'nominated')}
        require(all(isinstance(v, str) if k != 'nominated' else type(v) is bool
                    for k, v in filters.items()), 'RESEARCH_INSPECT_CONTRACT')
        chosen = [key for key in (dict.fromkeys(ids) if ids is not None else sorted(self.items))
                  if all(self.items[key][k] == v for k, v in filters.items())]
        if within is not None and chosen and all(self.items[key]['kind'] == 'HISTORICAL_BAR' for key in chosen):
            chosen.sort(key=lambda key: self.items[key]['payload']['open_ms'])
        if question.get('after') is not None:
            require(question['after'] in chosen, 'RESEARCH_CURSOR_UNKNOWN')
            chosen = chosen[chosen.index(question['after']) + 1:]
        rows, details = [], []
        page = {'items': rows, 'remaining': len(chosen), 'after': None, 'detail_omitted': details}
        longest = max(chosen, key=len, default='')
        used = wire_size({'inspection': {**page, 'after':longest,
                         **({'after_ref':longest} if references else {})}})
        for key in chosen:
            row = self.items[key]
            if references:
                row = {**row, 'ref':references.show(key)}
            length = wire_size(row) + bool(rows)
            if used + length > min(size, capacity):
                if not rows:
                    details.append({'id': key, 'bytes': length,
                                    **({'ref':row['ref']} if references else {})})
                break
            rows.append(row)
            used += length
        page.update(remaining=len(chosen) - len(rows),
                    after=rows[-1]['id'] if rows and len(rows) < len(chosen) else None)
        if references and page['after']:
            page['after_ref'] = references.show(page['after'])
        return page


    def answer_view(self, answer, as_of, capacity, *, references=None):
        """Present meaningful records before making their IDs citable."""
        ids = answer.get('evidence_ids', ())
        scope = answer.get('scope', {})
        scope = scope if isinstance(scope,dict) else {}
        rows = [self.items[i] for i in dict.fromkeys(ids) if i in self.items]
        # Historical replay can answer with exact child bars; live mode returns their parent.
        bars = [r for r in rows if r['kind'] == 'HISTORICAL_BAR']
        for parent in (r for r in rows if r['kind'] == 'HISTORY'):
            bars.extend(self.items[i] for i in parent['depends_on']
                        if i in self.items and self.items[i]['kind'] == 'HISTORICAL_BAR')
        if bars and all(r['qualification'] == 'QUALIFIED' and r['symbol'] == scope.get('symbol')
                        and r['timeframe'] == scope.get('timeframe') for r in bars):
            ordered = sorted({r['id']:r for r in bars}.values(), key=lambda r:r['payload']['open_ms'])
            start, end = scope.get('start'), scope.get('end')
            from .observations import WIDTHS
            width = WIDTHS.get(scope['timeframe'], 0)
            if (start and end and width and len(ordered)*width == (utc(end)-utc(start)).total_seconds()
                    and all(r['payload']['open_ms'] == int(utc(start).timestamp()*1000)+i*width*1000
                            and int(utc(r['payload']['end']).timestamp()*1000)==r['payload']['open_ms']+width*1000
                            for i,r in enumerate(ordered))):
                lo = min(ordered, key=lambda r:quantity(r['payload']['low']))
                hi = max(ordered, key=lambda r:quantity(r['payload']['high']))
                prices = {'open':quantity(ordered[0]['payload']['open']),
                          'close':quantity(ordered[-1]['payload']['close']),
                          'low':quantity(lo['payload']['low']), 'high':quantity(hi['payload']['high'])}
                prices['range'] = prices['high'] - prices['low']
                progression = {}
                if scope.get('operation') == 'CLOSED_HISTORY':
                    progression['recent_closes'] = [{'end': r['payload']['end'], 'close': r['payload']['close'],
                                                     'low': r['payload']['low'], 'high': r['payload']['high']}
                                                    for r in ordered[-12:]]
                key = self.add('HISTORY_CALCULATION', scope['symbol'], scope['timeframe'], end,
                    {'calculation':'CLOSED_WINDOW_PRICE_PATH_SUMMARY','start':start,'end':end,
                     'bars':len(ordered),'high_bar_end':hi['payload']['end'],'low_bar_end':lo['payload']['end'],
                     **progression, 'limitation': 'Window extrema give scale. Use the ordered bars or a scoped '
                                                   'method to assess acceptance, retests and structural events.'},
                    numbers={k:{'value':v,'units':'USDT_PER_BASE'} for k,v in prices.items()},
                    dependencies=(r['id'] for r in ordered),
                    available_at=max((r['available_at'] for r in ordered if r['available_at']), key=utc, default=None),
                    evaluation=True)
                rows = [self.items[key], *(r for r in rows if r['id'] != key
                                           and r['kind'] not in ('HISTORY','HISTORICAL_BAR'))]
        contents, presented = [], []
        history = next((r['payload'].get('history_id', r['id']) for r in rows
                        if r['kind']=='HISTORY_CALCULATION' and r['payload'].get('calculation') in
                        ('CLOSED_WINDOW_PRICE_PATH_SUMMARY', 'CUTOFF_REFRESH')), None)
        view = {'observations':contents, 'presented_ids':presented,
                'detail_access': {'symbol':scope.get('symbol'), 'timeframe':scope.get('timeframe'),
                                  'within':references.show(history) if references and history else history},
                'detail_records':len(set(ids) | {r['id'] for r in rows}),
                'limitation':answer.get('reason')}
        if answer.get('question_id'):
            view['detail_access']['question_id'] = answer['question_id']
        unpresented = 'No substantive result fit. Inspect this question or request its evidence by scope.'
        used = wire_size({**view, 'limitation':view['limitation'] or unpresented})
        for row in rows:
            if row['kind'] in ('HISTORY','HISTORICAL_BAR'):
                continue
            payload = row['payload']
            if row['kind']=='CANDIDATE':
                payload = {k:payload[k] for k in (
                    'primary_family','method_ids','reference_id','qualification','window_start','event_ids',
                    'trigger_to_investigate','invalidating_evidence','hypotheses','assessment','prior_candidate_id')
                           if k in payload}
                hypotheses = (asdict(row) if is_dataclass(row) else row
                              for row in payload.get('hypotheses', ()))
                payload['hypotheses'] = [
                    {key: row[key] for key in ('family', 'direction', 'verdict', 'next_discriminator')
                     if key in row}
                    for row in hypotheses]
            elif row['kind']=='STRUCTURAL_ROOM':
                payload = {k:v for k,v in payload.items() if k != 'evidence_ids'}
                if references:
                    payload['candidate_ref'] = references.show(payload['candidate_id'])
            elif row['kind']=='METHOD':
                result = payload.get('result', {})
                payload = {k:payload[k] for k in ('method','status','qualification','claim_scope') if k in payload}
                if 'family' in result:
                    payload.update({k:result[k] for k in ('family', 'stage', 'direction', 'verdict', 'rivals',
                                                         'unknowns', 'origin', 'scope', 'formula_version')
                                    if k in result})
                    payload['value'] = result.get('details', {})
                    events = result.get('timeline', ())
                    payload['event_count'] = len(events)
                    payload['timeline'] = [{k:e[k] for k in ('id', 'kind', 'stage', 'known_at', 'available_at', 'direction')
                                            if k in e} for e in events]
                elif result.get('value') is not None:
                    payload['value'] = result['value']
                if payload.get('status') == 'NO_EVENT_IN_COMPLETE_WINDOW':
                    payload['evaluated_window'] = {k:scope.get(k) for k in ('start', 'end')}
                if result.get('reason'):
                    payload['reason'] = result['reason']
            elif row['kind']=='HISTORY_CALCULATION' and payload.get('calculation') == 'BAR_FLOW':
                payload = {**payload, 'limitation':'Candle-reported taker buy minus sell volume. '
                           'The aggregates do not establish executed price bins, trade sequence or absorption.'}
            if row['kind']=='FORMULA_SCREEN':
                payload = {k:v for k,v in payload.items() if k not in ('coverage_gaps','provider_receipts')}
                payload['coverage_gap_counts'] = dict(Counter(row['payload']['coverage_gaps'].values()))
            # Preserve a requestable pointer to detailed original data without sending dependencies.
            shown = {k:row[k] for k in ('id','kind','symbol','timeframe','cutoff','qualification','numbers')}
            if references:
                shown['ref'] = references.show(row['id'])
            shown['observations'] = payload
            shown['temporal_status'] = ('DATED' if row['cutoff'] and row['timeframe'] in TIMEFRAMES
                and utc(row['cutoff']) < utc(closed_cutoff(as_of,row['timeframe'])) else 'AT_REQUEST_CUTOFF')
            size = wire_size(shown)
            if row['kind'] == 'METHOD' and size > min(8192, capacity-used):
                # A large result stays available by ID. Retain its summary and
                # recent events without sending embedded inputs and method graphs.
                value = payload.pop('value', None)
                if isinstance(value, dict):
                    summary = {k:v for k,v in value.items() if not isinstance(v, (dict, list, tuple))}
                    if summary:
                        payload['value'] = summary
                if len(payload.get('timeline', ())) > 6:
                    payload['timeline'] = payload['timeline'][-6:]
                payload['detail_omitted'] = True
                size = wire_size(shown)
            citable = (row['kind'] != 'METHOD' or shown['numbers'] or
                    (payload.get('status') == 'NO_EVENT_IN_COMPLETE_WINDOW' and 'evaluated_window' in payload)
                    or (payload.get('status') == 'COMPUTED' and
                        (payload.get('value') is not None or payload.get('timeline'))))
            # The investigation response repeats presented_ids as evidence_ids.
            size += bool(contents) + (2 * (wire_size(row['id']) + 1) if citable else 0)
            if used + size > capacity:
                continue
            used += size
            contents.append(shown)
            if citable:
                presented.append(row['id'])
        view['detail_records'] = len((set(ids) | {r['id'] for r in rows}) - set(presented))
        if rows and not presented and not view['limitation']:
            view['limitation'] = unpresented
        return view

    def summary(self):
        counts = Counter((row['timeframe'], row['kind']) for row in self.items.values())
        return {tf: {kind: count for (interval, kind), count in sorted(counts.items()) if interval == tf}
                for tf in (*TIMEFRAMES, 'CURRENT', 'MARKET')}


def citations(ids, evidence):
    require(isinstance(ids, list) and all(isinstance(i, str) and i in evidence for i in ids),
            'RESEARCH_CITATION_UNKNOWN')
    return list(dict.fromkeys(ids))


def quantity(value):
    try:
        require(type(value) in (str, int, float, Decimal), 'RESEARCH_NUMERIC_TYPE')
        value = Decimal(str(value))
        require(value.is_finite() and abs(value.adjusted()) <= 100, 'RESEARCH_NUMERIC_RANGE')
        return value
    except DecimalException:
        raise ContractError('RESEARCH_NUMERIC_TYPE') from None


def numeric_claim(raw, evidence, *, as_of=None, historical=False):
    require(isinstance(raw, dict) and {'evidence_id', 'field'} <= set(raw)
            <= {'evidence_id', 'field', 'value', 'units', 'symbol', 'timeframe'}
            and all(isinstance(raw[k], str) for k in ('evidence_id', 'field')),
            'RESEARCH_NUMERIC_CONTRACT')
    item = evidence.get(raw['evidence_id'])
    if item and item['kind'] == 'BROAD_SCOPE' and as_of is not None:
        from .research_evidence import comparison_measurement
        item = comparison_measurement(evidence, item, raw['field'], as_of)
    field = item and item['numbers'].get(raw['field'])
    require(field and item['qualification'] == 'QUALIFIED'
            and ('units' not in raw or field['units'] == raw['units'])
            and ('value' not in raw or quantity(field['value']) == quantity(raw['value']))
            and all(k not in raw or raw[k] == item[k] for k in ('symbol', 'timeframe')),
            'RESEARCH_NUMERIC_BINDING')
    if as_of and item['available_at']:
        require(utc(item['available_at']) <= utc(as_of), 'RESEARCH_EVIDENCE_NOT_YET_AVAILABLE')
    if as_of:
        from .revalidation import changed_research_dependencies
        checked = {'evidence_ids':[item['id']], 'historical':[item['id']] if historical else []}
        require((historical or item['kind'] != 'HISTORICAL_BAR') and
                not changed_research_dependencies(checked, evidence, as_of),
                'RESEARCH_NUMERIC_HISTORICAL_SCOPE' if historical else 'RESEARCH_NUMERIC_CURRENT_SCOPE')
    return {**raw, 'value': field['value'], 'units':field['units'], 'symbol': item['symbol'],
            'timeframe': item['timeframe'], 'cutoff': item['cutoff'],
            'available_at': item['available_at'], 'qualification': item['qualification'],
            'temporal_use': 'HISTORICAL' if historical else 'CURRENT'}


def measurement_text(value, units):
    number = Decimal(str(value))
    if units in ('FRACTION', 'PERCENTILE_FRACTION', 'FUNDING_RATE_FRACTION'):
        number = number.scaleb(2)
        units = '%'
    units = {'USDT_PER_BASE':'USDT per base unit', 'BASE':'base units', 'BPS':'bps',
             'COUNT':'', 'QUOTE_VOLUME_RATIO':'×', 'GROSS_PRICE_RATIO':'×'}.get(units, units)
    value = str(number.normalize()) if number == 0 else format(number, '.7g')
    if 'e' not in value.lower() and '.' in value:
        value = value.rstrip('0').rstrip('.')
    return f'{value}{units}' if units in ('%', '×') else f'{value} {units}'.rstrip()


def inline_measurements(texts, resolve, bind):
    tokens = {match[0]: (match[1], match[2]) for text in texts if isinstance(text, str)
              for match in MEASUREMENT.finditer(text)}
    return {token:bind({'evidence_id':resolve(ref), 'field':field})
            for token, (ref, field) in tokens.items()}


def prose(value, claims=(), symbol='', symbols=(), inline=None):
    require(isinstance(value, str) and bool(value.strip()), 'RESEARCH_TEXT_REQUIRED')
    scrubbed = MARKER.sub('', MEASUREMENT.sub('', value))
    for name in {symbol, *symbols} - {''}:
        scrubbed = re.sub(r'(?<!\w)' + re.escape(name) + r'(?!\w)', '', scrubbed, flags=re.I)
    scrubbed = re.sub(r'\b(?:M(?:0[1-9]|[12][0-9]|3[0-3])|F[1-9]|15M|1H|4H)\b', '', scrubbed, flags=re.I)
    require(not NUMBER.search(scrubbed) and not re.search(r'\{number:', scrubbed)
            and not ('{number:' in value and re.search(r'\b(?:probabilit\w*|odds)\b', scrubbed, flags=re.I)),
            'RESEARCH_UNBOUND_NUMERIC_PROSE')

    def describe(claim, formatted):
        label = ' '.join(filter(None, (claim['symbol'], claim['timeframe'].upper(),
                                       claim['field'].replace('_',' '))))
        if claim['temporal_use'] == 'HISTORICAL':
            label = f"historical {label} at {claim['cutoff'] or claim['available_at']}"
        return f"{formatted} ({label})"

    def indexed(match):
        token = match[1]
        require(len(token) < 10 and int(token) < len(claims), 'RESEARCH_NUMERIC_BINDING')
        claim = claims[int(token)]
        return describe(claim, f"{claim['value']} {claim['units']}")

    def direct(match):
        require(inline and match[0] in inline, 'RESEARCH_NUMERIC_BINDING')
        claim = inline[match[0]]
        return describe(claim, measurement_text(claim['value'], claim['units']))

    return MEASUREMENT.sub(direct, MARKER.sub(indexed, ' '.join(value.split())))


def scenario(raw, visible, evidence, claims, scope, as_of, *, inline=None):
    if raw is None:
        return {'status': 'UNKNOWN'}
    required = {'method', 'basis', 'low_multiple', 'high_multiple', 'horizon_bars', 'assumptions'}
    require(isinstance(raw, dict) and required <= set(raw) <= required | {'rationale'}
            and raw['method'] in ('HISTORICAL_RANGE_SCENARIO', 'EVIDENCE_SCALED_SCENARIO'),
            'RESEARCH_SCENARIO_CONTRACT')
    require(isinstance(raw['basis'], dict) and isinstance(raw['basis'].get('evidence_id'), str)
            and raw['basis']['evidence_id'] in visible,
            'RESEARCH_CITATION_UNKNOWN')
    basis = numeric_claim(raw['basis'], evidence, as_of=as_of, historical=True)
    item = evidence[basis['evidence_id']]
    require(basis['units'] == 'USDT_PER_BASE' and quantity(basis['value']) > 0
            and item['kind'] != 'STRUCTURAL_ROOM' and basis['symbol'] == scope[0]
            and (raw['method'] != 'HISTORICAL_RANGE_SCENARIO' or item['kind'] == 'HISTORY_CALCULATION'
                 and basis['field'] == 'range' and basis['timeframe'] == scope[1])
            and (raw['method'] != 'EVIDENCE_SCALED_SCENARIO' or basis['field'] in
                 {'candle_range','range','body_size','atr_explicit','atr14','tr','structural_height'}
                 and isinstance(raw.get('rationale'), str)), 'RESEARCH_SCENARIO_BASIS')
    low, high = (quantity(raw[k]) for k in ('low_multiple', 'high_multiple'))
    require(0 <= low <= high and (raw['horizon_bars'] is None or
            type(raw['horizon_bars']) is int and raw['horizon_bars'] > 0), 'RESEARCH_SCENARIO_RANGE')
    return {'status': 'CONDITIONAL_SCENARIO', 'method': raw['method'], 'basis': basis,
            'assumptions': prose(raw['assumptions'], claims, scope[0], inline=inline),
            'rationale': prose(raw['rationale'], claims, scope[0], inline=inline) if 'rationale' in raw else None,
            'low_multiple': str(low), 'high_multiple': str(high),
            'low': str(quantity(basis['value']) * low), 'high': str(quantity(basis['value']) * high),
            'units': basis['units'], 'horizon_bars': raw['horizon_bars'], 'timeframe': scope[1]}


def bind_room(room_id, candidate, direction, method, scope, as_of, visible, evidence):
    require(isinstance(room_id, str) and room_id in visible, 'RESEARCH_ROOM_BINDING')
    record = visible[room_id]
    room = record['payload']
    paired = room.get('candidate_id')
    require(record['kind'] == 'STRUCTURAL_ROOM' and record['qualification'] == 'QUALIFIED'
            and (record['symbol'], record['timeframe']) == scope
            and isinstance(paired, str) and paired in visible and (candidate is None or candidate == paired),
            'RESEARCH_ROOM_BINDING')
    card = visible[paired]
    deps = set(record['depends_on'])
    obstacle_id = room.get('first_obstacle_id')
    obstacle = evidence.get(obstacle_id)
    require(card['kind'] == 'CANDIDATE' and (card['symbol'], card['timeframe']) == scope
            and card['cutoff'] == record['cutoff'] and paired in deps
            and room['reference_id'] == card['payload']['reference_id']
            and room['reference_id'] in card['depends_on']
            and room['family'] == card['payload']['primary_family']
            and room['direction'] == direction and direction in ('BULLISH','BEARISH')
            and (method is None or method in (*room['methods'], room['family']))
            and room['status'] in ('ROOM_OBSERVED','ROOM_AT_OBSTACLE','ROOM_EXHAUSTED')
            and room['price_scope'] in ('CURRENT_POINT','LATEST_CLOSED_CUTOFF')
            and obstacle_id in deps and obstacle and obstacle['kind'] == 'REFERENCE'
            and obstacle['symbol'] == scope[0] and obstacle_id != room['reference_id']
            and utc(room['obstacle_known_at']) <= utc(record['cutoff'])
            and (not obstacle['valid_until'] or utc(as_of) <= utc(obstacle['valid_until']))
            and (not record['valid_until'] or utc(as_of) <= utc(record['valid_until']))
            and utc(record['cutoff']) == utc(closed_cutoff(as_of, scope[1])),
            'RESEARCH_ROOM_BINDING')
    from .revalidation import changed_research_dependencies
    if room.get('obstacle_scope') == 'HIGHER_TIMEFRAME' or room.get('obstacle_history_id'):
        lane = obstacle['timeframe']
        compatible = (WIDTHS[lane] > WIDTHS[scope[1]] if room.get('obstacle_scope') == 'HIGHER_TIMEFRAME'
                      else lane == scope[1]) if lane in WIDTHS else False
        require(compatible and room['obstacle_timeframe']==lane
                and utc(room['obstacle_cutoff'])==utc(closed_cutoff(record['cutoff'],lane))
                and any((not room.get('obstacle_history_id') or i == room['obstacle_history_id'])
                    and (basis:=evidence.get(i)) and basis['kind']=='HISTORY'
                    and basis['qualification']=='QUALIFIED' and basis['symbol']==scope[0]
                    and basis['timeframe']==lane and utc(basis['cutoff'])==utc(room['obstacle_cutoff'])
                    and set(obstacle['depends_on']) <= set(basis['depends_on']) for i in deps),
                'RESEARCH_ROOM_BINDING')
    require(not changed_research_dependencies({'evidence_ids':[room_id], 'historical':[room_id]},
                                              evidence, as_of), 'RESEARCH_ROOM_BINDING')
    current_point = room['price_scope'] == 'CURRENT_POINT'
    price_field = 'RESEARCH_PRICE' if current_point else 'STRUCTURAL_CUTOFF_PRICE'
    price_id = room.get('price_evidence_id')
    if price_id is None:
        # Older measured-room records carry the qualified price as a
        # dependency without a redundant price pointer in the payload.
        prices = [i for i in deps if i in evidence and price_field in evidence[i]['numbers']]
        require(len(prices) == 1, 'RESEARCH_ROOM_BINDING')
        price_id = prices[0]
    require(price_id in deps and (price := evidence.get(price_id))
            and price['symbol'] == scope[0] and price['timeframe'] == ('CURRENT' if current_point else scope[1]),
            'RESEARCH_ROOM_BINDING')
    measurement = numeric_claim({'evidence_id':price_id, 'field':price_field, 'units':'USDT_PER_BASE'},
                                evidence, as_of=as_of)
    value = quantity(measurement['value'])
    sign = 1 if direction == 'BULLISH' else -1
    edge = quantity(obstacle['payload']['lo' if sign > 0 else 'hi'])
    require(value > 0 and ('reference_price' not in room or quantity(room['reference_price']) == value)
            and ('price_cutoff' not in room or utc(room['price_cutoff']) == utc(price['cutoff']))
            and edge == quantity(room['level'])
            and max(Decimal(0), sign * (edge - value)) == quantity(room['gross_room']),
            'RESEARCH_ROOM_BINDING')
    return paired, room


def validate_finding(raw, visible, members, as_of, *, evidence=None, resolve=None):
    evidence = evidence if evidence is not None else visible
    fields = {'id', 'symbol', 'timeframe', 'status', 'priority', 'structure', 'maturity',
              'direction', 'trigger', 'invalidation', 'rival', 'uncertainty', 'support',
              'contradiction', 'scenario', 'room_evidence_id', 'method'}
    optional = {'facts','historical','candidate_evidence_id','higher_room_evidence_id','prospective_view','reassess_after_bars'}
    require(isinstance(raw, dict) and fields <= set(raw) <= fields | optional,
            'RESEARCH_FINDING_CONTRACT')
    key, symbol, tf = (raw[k] for k in ('id', 'symbol', 'timeframe'))
    require(isinstance(key, str) and re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,79}', key)
            and isinstance(symbol, str) and symbol in members and tf in TIMEFRAMES
            and raw['status'] in ('SUPPORTED', 'CONDITIONAL', 'REJECTED', 'UNKNOWN')
            and raw['direction'] in ('BULLISH', 'BEARISH', 'TWO_SIDED', 'UNKNOWN')
            and type(raw['priority']) is int and raw['priority'] > 0
            and raw['maturity'] in ('EARLY', 'DEVELOPING', 'MATURE', 'FAILED', 'UNKNOWN')
            and (raw['method'] is None or isinstance(raw['method'], str)
                 and re.fullmatch(r'M(?:0[1-9]|[12]\d|3[0-3])|F[1-9]', raw['method'])),
            'RESEARCH_FINDING_SCOPE')
    support = citations(raw['support'], visible)
    contradiction = citations(raw['contradiction'], visible)
    historical = citations(raw.get('historical', []), visible)
    require(not set(support) & set(contradiction), 'RESEARCH_CITATION_CONFLICT')
    facts = raw.get('facts', [])
    require(isinstance(facts, list), 'RESEARCH_NUMERIC_CONTRACT')

    def bind_claim(fact, *, explicit=False):
        require(isinstance(fact, dict) and isinstance(fact.get('evidence_id'), str)
                and fact['evidence_id'] in visible, 'RESEARCH_NUMERIC_BINDING')
        item = evidence[fact['evidence_id']]
        if explicit and (item['symbol'], item['timeframe']) != (symbol, tf):
            require(fact.get('symbol') == item['symbol'] and fact.get('timeframe') == item['timeframe'],
                    'RESEARCH_NUMERIC_COMPARISON_SCOPE')
        return numeric_claim(fact, evidence, as_of=as_of, historical=fact['evidence_id'] in historical)

    claims = [bind_claim(fact, explicit=True) for fact in facts]
    narrative_keys = (*FINDING_NARRATIVE, *(['prospective_view'] if 'prospective_view' in raw else []))
    texts = [raw[k] for k in narrative_keys]
    if isinstance(raw['scenario'], dict):
        texts.extend(raw['scenario'].get(k) for k in ('assumptions', 'rationale'))
    inline = inline_measurements(texts, resolve or (lambda value:value), bind_claim)
    require(set(historical) <= set(support + contradiction) | {f['evidence_id'] for f in
            (*claims, *inline.values())}, 'RESEARCH_HISTORICAL_CITATION')
    forecast = scenario(raw['scenario'], visible, evidence, claims, (symbol, tf), as_of, inline=inline)
    reassess = raw.get('reassess_after_bars')
    require(reassess is None or type(reassess) is int and reassess>0 and
            forecast.get('horizon_bars') in (None,reassess), 'RESEARCH_REASSESSMENT_HORIZON')
    room_id = raw['room_evidence_id']
    higher_id = raw.get('higher_room_evidence_id')
    candidate = raw.get('candidate_evidence_id')
    require(candidate is None or isinstance(candidate, str), 'RESEARCH_ROOM_BINDING')
    room = None
    higher_room = None
    if room_id is not None:
        candidate, room = bind_room(room_id, candidate, raw['direction'], raw['method'],
                                    (symbol, tf), as_of, visible, evidence)
        require(room.get('obstacle_scope') != 'HIGHER_TIMEFRAME'
                and not ({candidate, room_id} & (set(historical) | set(contradiction))),
                'RESEARCH_ROOM_BINDING')
        if candidate not in support:
            support.append(candidate)
    if higher_id is not None:
        candidate, higher_room = bind_room(higher_id,candidate,raw['direction'],raw['method'],
                                          (symbol,tf),as_of,visible,evidence)
        require(higher_room.get('obstacle_scope')=='HIGHER_TIMEFRAME'
                and higher_id!=room_id and not ({candidate,higher_id} & (set(historical)|set(contradiction))),
                'RESEARCH_ROOM_BINDING')
        if candidate not in support:
            support.append(candidate)
    active = raw['status'] in ('SUPPORTED', 'CONDITIONAL')
    if candidate is not None:
        require(candidate in support and evidence[candidate]['kind'] == 'CANDIDATE'
                and (evidence[candidate]['symbol'], evidence[candidate]['timeframe']) == (symbol, tf),
                'RESEARCH_CANDIDATE_BINDING')
    if active:
        require(raw['method'] not in ('M14', 'M15'), 'RESEARCH_METHOD_DEFINITION_PENDING')
        require(any(evidence[i]['symbol'] == symbol and evidence[i]['timeframe'] == tf
                    and evidence[i]['cutoff'] is not None
                    and evidence[i]['qualification'] == 'QUALIFIED'
                    and evidence[i]['kind'] not in ('NOMINATION', 'SOURCE_GAP')
                    and i not in historical for i in support), 'RESEARCH_FINDING_NEEDS_SCOPED_SUPPORT')
    if raw['status'] == 'SUPPORTED':
        require(all(evidence[i]['qualification'] == 'QUALIFIED' for i in support if i not in historical),
                'RESEARCH_FINDING_SUPPORT_UNQUALIFIED')
    if raw['status'] == 'SUPPORTED' and raw['method']:
        require(raw['method'] not in ('M32', 'M33') and
                any(evidence[i]['kind'] == 'METHOD' and evidence[i]['symbol'] == symbol
                    and evidence[i]['timeframe'] == tf and evidence[i]['payload'].get('method') == raw['method']
                    and evidence[i]['payload'].get('status') == 'COMPUTED'
                    and evidence[i]['qualification'] == 'QUALIFIED'
                    and (raw['method'] not in ('F1','F2','F4','M01','M02') and
                         evidence[i]['payload'].get('qualification') == 'QUALIFIED_SOURCE_SCOPE'
                         or raw['method'] in ('F1','F2','F4','M02') and
                         evidence[i]['payload'].get('qualification') == 'QUALIFIED_CLOSED_STRUCTURAL_PREDICATE'
                         and evidence[i]['payload'].get('qualified_event_ids')
                         or raw['method']=='M01' and evidence[i]['payload'].get('qualification') in
                         ('QUALIFIED_CLOSED_HISTORY_COMPONENT','QUALIFIED_SOURCE_SCOPE') and
                         (evidence[i]['payload'].get('result',{}).get('value') or {}).get('swings'))
                    and i not in historical for i in support), 'RESEARCH_METHOD_SUPPORT_REQUIRED')
    facts_by_field = {(f['evidence_id'], f['field']):f for f in (*claims, *inline.values())}
    ids = list(dict.fromkeys([*support, *contradiction, *(i for i, _ in facts_by_field),
                             *([forecast['basis']['evidence_id']] if raw['scenario'] else []),
                             *(i for i in (room_id,higher_id) if i)]))
    narrative = {k: prose(raw[k], claims, symbol, symbols=members, inline=inline) for k in narrative_keys}
    return {**raw, **narrative, 'support': support, 'contradiction': contradiction,
            **({'candidate_evidence_id':candidate} if candidate else {}),
            'facts': list(facts_by_field.values()),
            'inline_fact_ids': sorted({(f['evidence_id'], f['field']) for f in inline.values()}),
            'historical': historical,
            'scenario': forecast, 'evidence_ids': ids, 'accepted_as_of': as_of,
            **({'higher_room':higher_room} if higher_room else {}),
            'analytical_historical_ids': [forecast['basis']['evidence_id']] if raw['scenario'] and
            forecast['basis']['evidence_id'] not in (set(support + contradiction) | {
                claim['evidence_id'] for claim in facts_by_field.values() if claim['temporal_use']=='CURRENT'}) else [],
            'room': room if room is not None else {'status': 'UNKNOWN'}}


def _current_freshness(changed):
    if any(row['reason'] in ('MATERIAL_DEPENDENCY_UNAVAILABLE','EVIDENCE_NOT_YET_AVAILABLE')
           for scope in changed.values() for row in scope['dependencies']):
        return 'EVIDENCE_UNAVAILABLE'
    return 'DATED_CONTEXT' if changed else 'CURRENT'


def _context_freshness(note, changed):
    if changed:
        return _current_freshness(changed)
    return ('SNAPSHOT_CONTEXT' if set(note['evidence_ids']) <= set(note.get('historical', ())) else 'CURRENT')


def frozen_replay_refresh(results):
    return bool(results) and all(r.get('scope') == 'NO_LATER_FROZEN_OBSERVATIONS'
                                 and r.get('status') == 'UNANSWERED' for r in results)


def run_research(*, run_id, index, members, coverage, context, clock, remaining, exchange,
                 investigate, refresh, checkpoint=None, reserve=PUBLICATION_RESERVE_SECONDS,
                 rolling_context=None, publish_overview=None, progress=None):
    """The same request shape supports exploration, testing, revision and finalization."""
    from .revalidation import changed_research_dependencies

    exposed, examined, findings = set(context), set(), {}
    requests, questions, rejections, reconciliations = [], [], [], []
    requested, refreshed, question_ids = set(), {}, set()
    feedback, market_context, prepared = [], [], set()
    assessments, dispositions = {}, {}
    context_from_assessment = False
    rolling_status, carried = rolling_context or ('EMPTY', {})
    context_rows, context_result = {}, None
    contribution = {'status': 'NOT_SUBMITTED', 'evidence_ids': []}
    obligations = coverage.get('assessment_obligations', {})
    reconciling = False
    reconciliation_seen, finalization_seen = set(), set()
    finalization_reason = None
    presented_answers = {}
    inspected_answers = set()
    references = EvidenceReferences(run_id) if publish_overview is not None else None
    # The archived replay adapter predates explicit per-record refresh dependencies.
    refresh_accepts_dependencies = refresh is not None and any(
        parameter.kind == Parameter.VAR_KEYWORD or
        parameter.name == 'dependencies' and parameter.kind != Parameter.POSITIONAL_ONLY
        for parameter in callable_signature(refresh).parameters.values())

    def bind(row):
        return references.bind(row) if references else row

    def context_view(at):
        return {'rolling_status':rolling_status, 'last_submission':context_result,
                'items':{key:{**row, 'freshness':external_context.freshness(row, at)}
                         for key,row in {**carried, **context_rows}.items()}}

    overview_ref = None
    if publish_overview is not None:
        from .research_evidence import research_overview
        at = clock()
        overview, observations, presented = research_overview(
            run_id, index, members, coverage, context, context_view(at), at, references=references)
        overview['evidence_revision'] = fact_id(run_id, sorted(index.items))
        overview_ref = publish_overview(overview, observations)
        exposed.update(presented)
    delivery_reserve = min(reserve, DELIVERY_RESERVE_SECONDS)
    def usable_time():
        return remaining() - (delivery_reserve if reconciling else reserve)

    def seen_answer(question):
        return (presented_answers.get(question['question_id'], set()) |
                (set(question['evidence_ids']) & inspected_answers))

    def unresolved_questions():
        interpretations = {i for row in (*findings.values(), *assessments.values()) if row.get('status') != 'UNKNOWN'
                           for i in row['evidence_ids']}
        return [q['question_id'] for q in questions if q.get('essential', True)
                and q['question_id'] not in dispositions and
                (q['status'] != 'ANSWERED' or not seen_answer(q) & interpretations)]

    def question_followups(outstanding):
        from .research_evidence import investigation_correction
        followups = []
        for q in questions:
            if q['question_id'] not in outstanding:
                continue
            scope = q.get('scope')
            next_step = investigation_correction(q.get('reason'), scope)
            if not next_step:
                next_step = ('Interpret the answer, record ANSWERED_INCONCLUSIVE, or test a rival.'
                             if q['status'] == 'ANSWERED' else
                             'Use qualified alternative evidence for this scope, or retain the gap.')
            followups.append({**{k:q.get(k) for k in ('question_id', 'status', 'reason', 'scope')},
                              'inspect':{'question_id':q['question_id']} if q['evidence_ids'] else None,
                              'next':next_step})
        return followups

    def save_checkpoint():
        if checkpoint:
            checkpoint({'run_id':run_id, 'revision':fact_id(run_id, sorted(index.items)),
                        'requests':requests, 'findings':list(findings.values()), 'questions':questions,
                        'market_context':market_context, 'assessments':assessments,
                        'question_dispositions':dispositions, 'reconciliation':reconciliations,
                        'evidence':{key:index.items[key] for key in examined | requested},
                        'rejections':rejections})

    state, failure = 'INCOMPLETE', None
    diagnostic = checkpoint_diagnostic = None
    errors = []
    stage = investigation = None
    operation, last_completed = 'research_request', 'evidence_preparation'
    try:
        while usable_time() > 0:
            operation, investigation = 'research_request', None
            revision = fact_id(run_id, sorted(index.items))
            stage = 'RESEARCH_' + fact_id(run_id, len(requests), revision)[:32]
            compact_scope = {**coverage, 'price_coverage': {
                tf: {**row, 'exceptions': dict(Counter(x['reason'] for x in row.get('exceptions', {}).values()))}
                for tf, row in coverage.get('price_coverage', {}).items()},
                'assessment_obligations': {key: {k:v for k,v in row.items() if k != 'lead_symbols'}
                                           for key,row in obligations.items()}}
            body = {'schema_version': REQUEST, 'stage': stage, 'run_id': run_id, 'revision': revision,
                    'request_id': stage, 'as_of': clock(), 'feedback': feedback,
                    'accepted_assessments': sorted(assessments),
                    'research_seconds_remaining': max(0, int(usable_time())),
                    'findings': {key: {'status': row['status'], 'freshness': row.get('freshness'),
                                       'priority': row['priority'], 'evidence_ids': row['evidence_ids']}
                                 for key, row in findings.items()},
                    'trade_authorization': False}
            if overview_ref is None:
                body.update(index=index.summary(), coverage=compact_scope,
                            market_context=[index.items[i] for i in context])
                if carried or context_rows or context_result or rolling_status == 'UNAVAILABLE':
                    body['external_context'] = context_view(body['as_of'])
                    if len(encode(body, compact=True).encode()) + 128 >= PACKET_BYTES:
                        del body['external_context']
            else:
                body['overview'] = overview_ref
                if context_result:
                    body['external_context_status'] = context_result
                if context_rows:
                    body['external_source_refs'] = {references.show(i):i for i in context_rows}
                body['remaining_assessments'] = [k for k in obligations if k not in assessments]
                body['unresolved_questions'] = unresolved_questions()
                if body['unresolved_questions']:
                    followups = question_followups(set(body['unresolved_questions']))
                    # The IDs and inspection route remain usable if even the
                    # compact guidance would exceed the existing packet limit.
                    if wire_size({**body, 'question_followups':followups}) + 100 < PACKET_BYTES:
                        body['question_followups'] = followups
            request = {**body, 'material_sha256': digest(encode(body, compact=True).encode())}
            try:
                require(len(encode(request, compact=True).encode()) < PACKET_BYTES,
                        'RESEARCH_MODEL_PACKET_CAPACITY')
                operation = 'research_exchange'
                received = exchange(request, usable_time())
                operation = 'reply_validation'
                if isinstance(received, tuple):
                    received, response_digest = received
                else:
                    response_digest = digest(encode(received, compact=True).encode())
                reply = validate_reply(received, request)
            except ContractError as error:
                failure = str(error)
                interrupted = failure in ('FILE_STAGE_TIMEOUT', 'RUN_ABSOLUTE_RUNTIME_LIMIT',
                                          'RUNNER_CANCELLATION_REQUESTED')
                category = ('RESEARCH_INTERRUPTED' if interrupted else 'INVALID_RESEARCH_SUBMISSION'
                            if operation == 'reply_validation' or failure.startswith('RESEARCH_REPLY_')
                            else 'RESEARCH_TRANSPORT')
                diagnostic = failure_diagnostic(error, category, operation, request_id=stage,
                                                last_completed_operation=last_completed)
                failure = diagnostic.get('contract_code', 'RESEARCH_EXCHANGE_FAILED')
                state = 'INTERRUPTED' if interrupted else 'FAILED'
                break
            if remaining() <= 0:
                state, failure = 'INTERRUPTED', 'RUN_ABSOLUTE_RUNTIME_LIMIT'
                break
            requests.append({'id': stage, 'revision': revision, 'material_sha256': request['material_sha256'],
                             'response_sha256': response_digest, 'processing_status': 'VALIDATING_CONTENT'})
            operation, last_completed = 'validate_research_content', 'reply_validation'
            if progress:
                progress(operation)
            exposed.update(prepared)
            prepared = set()
            visible = {key: index.items[key] for key in exposed}
            errors, feedback = [], []
            if 'external_context' in reply:
                try:
                    eligible_context = {key: row for key, row in {**carried, **context_rows}.items()
                                        if overview_ref is not None or
                                        key in request.get('external_context', {}).get('items', {})}
                    revised, rows = external_context.accept(bind(reply['external_context']), eligible_context,
                                                            clock(), stage)
                    combined = {**context_rows, **rows}
                    require(len(encode(combined, compact=True).encode()) <= external_context.MAX_BYTES,
                            'EXTERNAL_CONTEXT_CAPACITY')
                    context_rows, contribution = combined, revised
                    context_result = 'ACCEPTED'
                except ContractError as error:
                    context_result = 'REJECTED'
                    issue = {'action':'EXTERNAL_CONTEXT','reason':str(error)}
                    if references:
                        feedback.append({'external_context_rejection':issue})
                    rejections.append(issue)
            accepted_universe = False
            for row in reply.get('assessments', []):
                try:
                    row = bind(row)
                    require(isinstance(row, dict) and {'scope','evidence_ids','interpretation'} <= set(row)
                            <= {'scope','evidence_ids','interpretation','facts'}
                            and isinstance(row['scope'], str) and row['scope'] in obligations,
                            'RESEARCH_ASSESSMENT_CONTRACT')
                    scope = row['scope']
                    ids = citations(row['evidence_ids'], visible)
                    scope_id = obligations[scope]['id']
                    if references and scope_id in visible and scope_id not in ids:
                        ids.insert(0, scope_id)
                    require(scope_id in ids, 'RESEARCH_ASSESSMENT_SCOPE')
                    scoped = [i for i in ids if visible[i]['qualification'] == 'QUALIFIED'
                              and (scope == 'universe' or visible[i]['timeframe'] == scope)]
                    require(scoped, 'RESEARCH_ASSESSMENT_QUALIFIED_EVIDENCE')
                    facts = row.get('facts', [])
                    require(isinstance(facts, list), 'RESEARCH_NUMERIC_CONTRACT')
                    at = clock()
                    def assessment_claim(fact):
                        require(isinstance(fact,dict) and isinstance(fact.get('evidence_id'), str)
                                and fact['evidence_id'] in scoped,
                                'RESEARCH_NUMERIC_BINDING')
                        bound = visible[fact['evidence_id']]
                        dated = (bound['timeframe'] in TIMEFRAMES and bound['cutoff'] and
                                 utc(bound['cutoff']) < utc(closed_cutoff(at,bound['timeframe'])))
                        return numeric_claim(fact, index.items, as_of=at,
                                             historical=bool(dated) or bound['kind']=='HISTORICAL_BAR')
                    claims = [assessment_claim(fact) for fact in facts]
                    inline = inline_measurements([row['interpretation']],
                        references.resolve if references else lambda value:value, assessment_claim)
                    bound_facts = {(f['evidence_id'], f['field']):f for f in (*claims, *inline.values())}
                    assessments[scope] = {**row, 'evidence_ids':ids, 'facts':list(bound_facts.values()),
                        'interpretation':prose(row['interpretation'],claims,symbols=members,inline=inline),
                        'evidence_cutoffs':{tf:sorted({visible[i]['cutoff'] for i in scoped
                            if visible[i]['timeframe']==tf and visible[i]['cutoff']}) for tf in TIMEFRAMES}}
                    examined.update(ids)
                    accepted_universe |= scope == 'universe'
                except ContractError as error:
                    scope = row.get('scope') if isinstance(row, dict) else None
                    known_scope = scope if isinstance(scope, str) and scope in obligations else None
                    correction = {'action':'ASSESSMENT','scope':known_scope,'reason':str(error)}
                    if known_scope is not None:
                        obligation = obligations[known_scope]
                        correction['scope_evidence_id'] = obligation['id']
                        correction['qualified_examples'] = [i for i in obligation.get('representatives', ()) if i in visible
                            and visible[i]['qualification'] == 'QUALIFIED']
                        if known_scope == 'universe':
                            correction['qualified_examples'] = [i for i in context if i in visible
                                and visible[i]['qualification'] == 'QUALIFIED']
                            correction['qualified_examples'].extend(i for i in visible if
                                visible[i]['kind']=='BROAD_DISTRIBUTION' and visible[i]['qualification']=='QUALIFIED')
                        if references:
                            lane = [i for i in visible if visible[i]['kind'] == 'BROAD_DISTRIBUTION'
                                    and visible[i]['qualification'] == 'QUALIFIED'
                                    and (known_scope == 'universe' or visible[i]['timeframe'] == known_scope)]
                            correction['qualified_refs'] = [references.show(i) for i in
                                sorted(lane or correction['qualified_examples'])]
                    errors.append(correction)
            for row in reply.get('dispositions', []):
                try:
                    row = bind(row)
                    require(isinstance(row, dict) and set(row) == {'question_id','resolution','reason','evidence_ids'}
                            and isinstance(row['question_id'], str)
                            and any(q['question_id'] == row['question_id'] for q in questions)
                            and row['resolution'] in ('ANSWERED_INCONCLUSIVE', 'RESOLVED_BY_ALTERNATE',
                                                      'WITHDRAWN_NOT_DECISION_CHANGING'),
                            'RESEARCH_QUESTION_DISPOSITION_CONTRACT')
                    ids = citations(row['evidence_ids'], visible)
                    target = next(q for q in questions if q['question_id'] == row['question_id'])
                    subject = target.get('scope', {})
                    scoped = {i for i in ids if visible[i]['symbol'] == subject.get('symbol')
                              and visible[i]['timeframe'] in (subject.get('timeframe'),'CURRENT')}
                    require(scoped and all(visible[i]['qualification'] == 'QUALIFIED' for i in ids)
                            and not changed_research_dependencies({'evidence_ids':ids, 'historical':ids},
                                                                 index.items, clock()),
                            'RESEARCH_QUESTION_DISPOSITION_EVIDENCE')
                    if row['resolution'] == 'ANSWERED_INCONCLUSIVE':
                        require(target['status'] == 'ANSWERED' and scoped & seen_answer(target),
                                'RESEARCH_QUESTION_DISPOSITION_EVIDENCE')
                    elif row['resolution'] == 'RESOLVED_BY_ALTERNATE':
                        require(scoped - set(target['evidence_ids']), 'RESEARCH_QUESTION_DISPOSITION_EVIDENCE')
                    dispositions[row['question_id']] = {**row, 'evidence_ids':ids,
                                                        'reason':prose(row['reason'], symbols=members)}
                    examined.update(ids)
                except ContractError as error:
                    errors.append({'action':'DISPOSITION', 'reason':str(error)})
            try:
                examined.update(citations(bind({'evidence_ids':reply.get('examined', [])})['evidence_ids'], visible))
            except ContractError as error:
                errors.append({'action': 'EXAMINED', 'reason': str(error)})
            for raw in reply.get('findings', []):
                try:
                    entry = validate_finding(bind(raw), visible, members, clock(), evidence=index.items,
                                             resolve=references.resolve if references else None)
                    original = findings.get(entry['id'])
                    require(original is None or (original['symbol'], original['timeframe']) ==
                            (entry['symbol'], entry['timeframe']), 'RESEARCH_FINDING_ID_COLLISION')
                    findings[entry['id']] = entry
                    examined.update(entry['evidence_ids'])
                except ContractError as error:
                    key = raw.get('id') if isinstance(raw, dict) else None
                    errors.append({'action': 'FINDING',
                                   'id': key if isinstance(key, str) and re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,79}', key) else None,
                                   'reason': str(error)})
            if 'context' in reply:
                try:
                    rows = reply['context']
                    if references and isinstance(rows, dict):
                        rows = [rows]
                    require(isinstance(rows, list), 'RESEARCH_CONTEXT_CONTRACT')
                    revised = []
                    for row in rows:
                        row = bind(row)
                        require(isinstance(row, dict) and {'text','evidence_ids'} <= set(row)
                                <= {'text','evidence_ids','historical'}, 'RESEARCH_CONTEXT_CONTRACT')
                        cites = citations(row['evidence_ids'], visible)
                        historical = citations(row.get('historical', []), visible)
                        require(cites and set(historical) <= set(cites), 'RESEARCH_CITATION_UNKNOWN')
                        revised.append({'text': prose(row['text'], symbols=members), 'evidence_ids': cites,
                                        'historical': historical, 'accepted_as_of': clock()})
                        examined.update(cites)
                    market_context = revised
                    context_from_assessment = False
                except ContractError as error:
                    errors.append({'action':'CONTEXT', 'reason':str(error),
                                   **({'field':'context', 'example':{'text':'Interpret the evidence',
                                       'evidence_ids':['USE_A_DISPLAYED_REF']}} if references else {})})
            elif references and accepted_universe and (context_from_assessment or not market_context):
                context_from_assessment = True
                universe = assessments['universe']
                market_context = [{'text':universe['interpretation'],
                    'evidence_ids':universe['evidence_ids'], 'historical':universe['evidence_ids'],
                    'evidence_cutoffs':universe['evidence_cutoffs'], 'accepted_as_of':clock()}]
            last_completed = 'validate_research_content'
            operation = 'targeted_investigation'
            slots = len(reply.get('investigate', ())) + len(reply.get('inspect', ()))
            presentation_left = max(0, PACKET_BYTES // 2 - wire_size(feedback) - 256)
            deferred = 0
            if reply.get('investigate'):
                # Preserve the accepted interpretation before a slower source batch.
                if any(k in reply for k in ('assessments','findings','context','external_context')):
                    try:
                        save_checkpoint()
                    except OSError as error:
                        checkpoint_diagnostic = failure_diagnostic(error, 'RESEARCH_STORAGE',
                            'research_checkpoint', request_id=stage)
                if progress:
                    progress(operation)
            for ordinal, question in enumerate(reply.get('investigate', []), 1):
                budget = presentation_left // slots
                slots -= 1
                if usable_time() <= 0:
                    slots -= len(reply['investigate']) - ordinal
                    errors.append({'action':'INVESTIGATE','reason':'RESEARCH_FINALIZATION_RESERVE'})
                    break
                try:
                    if references and isinstance(question, dict) and 'id' not in question:
                        question = {**question, 'id':f'q-{stage[9:]}-{ordinal}'}
                    qid = question.get('id') if isinstance(question, dict) else None
                    require(isinstance(qid, str) and qid and qid not in question_ids,
                            'RESEARCH_QUESTION_ID_INVALID_OR_DUPLICATE')
                    investigation = qid if re.fullmatch(r'[A-Za-z0-9_.:-]{1,120}', qid) else fact_id(qid)
                    operation = 'targeted_investigation'
                    answer = investigate(question, index, remaining=usable_time)
                    question_ids.add(qid)
                    questions.append(answer)
                    requested.update(answer.get('evidence_ids', ()))
                    last_completed, operation = 'targeted_investigation', 'investigation_presentation'
                    question_meta = {k:answer[k] for k in ('question_id', 'question', 'decision_effects',
                                                          'status', 'reason', 'scope', 'essential') if k in answer}
                    if answer.get('reason'):
                        from .research_evidence import investigation_correction
                        correction = investigation_correction(answer['reason'], question)
                        if correction:
                            question_meta['retry'] = correction
                    view = index.answer_view(answer, clock(),
                                             budget - wire_size({'question':question_meta}) - 20,
                                             references=references)
                    entry = {'question':{**question_meta, **view, 'evidence_ids':view['presented_ids']}}
                    size = wire_size(entry) + 1
                    if size > budget:
                        view['presented_ids'] = []
                        entry = {'question':{'question_id':qid, 'status':answer['status'],
                            'detail_access':{'question_id':qid},
                            'limitation':answer.get('reason') or 'Presentation capacity. Inspect this question.'}}
                        size = wire_size(entry) + 1
                    if size <= budget:
                        feedback.append(entry)
                        presentation_left -= size
                    else:
                        deferred += 1
                    ids = set(view['presented_ids'])
                    prepared.update(ids)
                    presented_answers[qid] = ids
                    answer['presented_ids'] = sorted(ids)
                except ContractError as error:
                    if operation == 'investigation_presentation' or str(error) in TERMINAL_RESEARCH_CODES:
                        raise
                    from .research_evidence import investigation_correction
                    issue = {'action': 'INVESTIGATE', 'reason': str(error)}
                    if correction := investigation_correction(issue['reason'], question):
                        issue['question_id'] = qid
                        issue['retry'] = correction
                    errors.append(issue)
                investigation = None
            operation = 'evidence_inspection'
            for ordinal, question in enumerate(reply.get('inspect', []), 1):
                budget = presentation_left // slots
                slots -= 1
                try:
                    query = bind(question)
                    if isinstance(query, dict) and 'question_id' in query:
                        query = dict(query)
                        key = query.pop('question_id')
                        original = next((q for q in questions if q['question_id'] == key), None)
                        require(original is not None and 'ids' not in query, 'RESEARCH_INSPECT_QUESTION')
                        query['ids'] = original.get('evidence_ids', [])
                    page = index.inspect(query, budget, references=references)
                    entry = {'inspection':page}
                    size = wire_size(entry) + 1
                    if size > budget:
                        deferred += 1
                        continue
                    requested.update(row['id'] for row in page['items'])
                    inspected = {row['id'] for row in page['items'] if 'payload' in row}
                    prepared.update(inspected)
                    inspected_answers.update(inspected)
                    feedback.append(entry)
                    presentation_left -= size
                except ContractError as error:
                    correction = {'action':'INSPECT', 'reason':str(error)}
                    if references and isinstance(question, dict):
                        correction['entry'] = ordinal
                        unknown = [value for key in ('ids','within','after')
                            for value in (question[key] if isinstance(question.get(key), list)
                                          else [question[key]] if key in question else [])
                            if isinstance(value, str) and value not in index.items
                            and value not in references.ids]
                        if unknown:
                            correction['unknown_references'] = [value[:80] for value in unknown[:10]]
                        correction['retry'] = 'Use a displayed ref or inspect by symbol, timeframe and kind.'
                    errors.append(correction)
            if deferred:
                feedback.append({'presentation_deferred':deferred,
                                 'retry':'Inspect a submitted question_id or request the symbol, timeframe and kind '
                                         'with fewer simultaneous inspection requests.'})
            revise = False
            if reply.get('finalize') and not (errors or reply.get('inspect') or reply.get('investigate')):
                finalization_reason = None
                if 'finalization_reason' in reply:
                    try:
                        finalization_reason = prose(reply['finalization_reason'], symbols=members)
                    except ContractError as error:
                        errors.append({'action': 'FINALIZE', 'reason': str(error)})
                reconciling = True
                operation = 'freshness_reconciliation'
                if progress:
                    progress(operation)
                now = clock()
                refresh_views, refresh_results = [], []
                for finding in [*findings.values(), *market_context]:
                    changed = changed_research_dependencies(finding, index.items, now)
                    finding['freshness'] = (_current_freshness(changed) if 'id' in finding else
                                            _context_freshness(finding, changed))
                    if not changed or finding.get('status') in ('REJECTED', 'UNKNOWN'):
                        continue
                    results = []
                    for scope in sorted(changed):
                        deps = [{**d, 'direct': d['id'] in finding['evidence_ids']}
                                for d in changed[scope]['dependencies']]
                        refresh_key = (scope, tuple(sorted((d['id'], d['direct'], d['reason']) for d in deps)))
                        if refresh_key not in refreshed:
                            if scope[0] not in members:
                                result = {'status': 'UNANSWERED', 'reason': 'CURRENT_MARKET_SCOPE_UNAVAILABLE'}
                            elif refresh is None or usable_time() <= 0:
                                result = {'status': 'UNANSWERED', 'reason': 'CURRENT_REFRESH_UNAVAILABLE'}
                            else:
                                options = {'dependencies': deps} if refresh_accepts_dependencies else {}
                                result = refresh(scope, index, remaining=usable_time, **options)
                            refreshed[refresh_key] = result
                            if result.get('status') == 'ANSWERED':
                                revise = True
                                requested.update(result.get('evidence_ids', ()))
                                refresh_views.append((result, scope))
                        results.append(refreshed[refresh_key])
                    refresh_results.extend(results)
                    record = {'finding_id': finding.get('id'), 'changed_dependencies': list(changed.values()),
                              'refresh': results}
                    signature = fact_id(record)
                    if signature in reconciliation_seen:
                        continue
                    reconciliation_seen.add(signature)
                    reconciliations.append(record)
                    feedback.append({'reconciliation':{
                        'finding_id':record['finding_id'],
                        'changed_scopes':[{'symbol':scope['symbol'],'timeframe':scope['timeframe'],
                            'required_cutoff':scope['required_cutoff'],
                            'reasons':sorted({d['reason'] for d in scope['dependencies']})}
                            for scope in changed.values()],
                        'refresh':[{'status':r['status'],'reason':r.get('reason')} for r in results]}})
                capacity = max(0, PACKET_BYTES // 2 - len(encode(feedback, compact=True).encode()))
                for result, (symbol, timeframe, _) in refresh_views:
                    scope_view = result.get('scope')
                    if not isinstance(scope_view, dict):
                        scope_view = {'symbol': symbol, 'timeframe': timeframe}
                    view = index.answer_view({**result, 'scope': scope_view}, clock(),
                                             capacity // len(refresh_views), references=references)
                    prepared.update(view['presented_ids'])
                    feedback.append({'refresh': view})
            rejections.extend(errors)
            if errors:
                feedback.append({'rejections': errors})
            requests[-1]['processing_status'] = 'PROCESSED_WITH_REJECTIONS' if errors else 'PROCESSED'
            last_completed, operation = operation, 'research_checkpoint'
            save_checkpoint()
            last_completed = 'research_checkpoint'
            if reply.get('finalize') and not (errors or revise or reply.get('inspect') or reply.get('investigate')):
                active = [f for f in findings.values() if f['status'] in ('SUPPORTED', 'CONDITIONAL')]
                outstanding = unresolved_questions()
                unassessed = sorted(obligations.keys() - assessments.keys())
                stale = sorted(f['id'] for f in active if f['freshness'] != 'CURRENT')
                stale_context = any(f['freshness'] not in ('CURRENT', 'SNAPSHOT_CONTEXT') for f in market_context)
                if (coverage.get('acquisition_complete') is True and obligations and assessments.keys() == obligations.keys()
                        and not outstanding and market_context and not stale and not stale_context
                        and any(index.items[i]['qualification'] == 'QUALIFIED'
                                for row in market_context for i in row['evidence_ids'])):
                    state = 'COMPLETE' if active else 'COMPLETE_EMPTY'
                elif (references and usable_time() > 0 and not finalization_reason
                      and not frozen_replay_refresh(refresh_results) and (
                        outstanding or unassessed or stale or stale_context or obligations and not market_context)):
                    unknown = sorted(f['id'] for f in findings.values() if f['status'] == 'UNKNOWN')
                    signature = fact_id(outstanding, unassessed, stale, stale_context, unknown, bool(market_context))
                    if signature not in finalization_seen:
                        finalization_seen.add(signature)
                        feedback.append({'finalization': {'unassessed': unassessed, 'stale_findings': stale,
                            'current_market_context_unverified': stale_context, 'context_missing': not market_context,
                            'essential_questions': question_followups(set(outstanding)),
                            'unresolved_hypotheses': unknown,
                            'next': 'Continue with a decision-changing question, revise the interpretation, '
                                    'or finalize with a reason why further work would add little.'}})
                        continue
                break
        else:
            state, failure = 'INTERRUPTED', 'RESEARCH_FINALIZATION_RESERVE'
    except Exception as error:
        diagnostic = failure_diagnostic(
            error, 'INTERNAL_RESEARCH', operation, request_id=stage,
            investigation_id=investigation, last_completed_operation=last_completed)
        failure = diagnostic.get('contract_code', 'RESEARCH_PROCESSING_FAILED')
        state = ('INTERRUPTED' if failure in ('RUN_ABSOLUTE_RUNTIME_LIMIT',
                 'RUNNER_CANCELLATION_REQUESTED') else 'FAILED')
    as_of = clock()
    selected = sorted(findings.values(), key=lambda f: (f['status'] in ('UNKNOWN', 'REJECTED'),
                                                        f['priority'], f['id']))
    gaps = []
    if diagnostic and requests and requests[-1]['processing_status'] == 'VALIDATING_CONTENT':
        requests[-1]['processing_status'] = 'PARTIALLY_PROCESSED'
        rejections.extend(errors)
        gaps.append('RESEARCH_SUBMISSION_PROCESSING_INTERRUPTED')
        try:
            save_checkpoint()
        except Exception as error:
            checkpoint_diagnostic = failure_diagnostic(error, 'RESEARCH_STORAGE', 'research_checkpoint',
                                                       request_id=stage)
    if diagnostic and diagnostic.get('investigation_id') and not any(
            q['question_id'] == diagnostic['investigation_id'] for q in questions):
        gaps.append('INVESTIGATION_UNFINISHED')
    if not coverage.get('acquisition_complete'):
        gaps.append('ESSENTIAL_ACQUISITION_INCOMPLETE')
    gaps.extend('UNASSESSED_'+key.upper() for key in obligations if key not in assessments)
    if not market_context:
        gaps.append('MARKET_ASSESSMENT_MISSING')
    gaps.extend('UNRESOLVED_QUESTION:'+key for key in unresolved_questions())
    contextual_index = EvidenceIndex()
    for key, row in {**{key: carried[key] for key in contribution['evidence_ids'] if key in carried},
                     **context_rows}.items():
        contextual_index.add(external_context.KIND, 'MARKET', 'MARKET', row['event_at'], row,
                             evidence_id=key, qualification='CONTEXT_ONLY', available_at=row['retrieved_at'])
    contribution.update(rolling_status=rolling_status, last_submission=context_result)
    if 'structure_complete' in coverage:
        groups = {'METHODS':'closed_history','CLOSED_HISTORY':'closed_history',
                  'HISTORICAL_RANGE':'closed_history','BAR_FLOW':'closed_history',
                  'ANCHORED_VALUE':'closed_history','RELATIVE_STRENGTH':'closed_history',
                  'SPECIALIST_EVIDENCE':'specialist','SPECIALIST_POINT':'specialist',
                  'FORMULA_EVALUATE':'targeted_formula','FORMULA_SCREEN':'broad_formula'}
        attempted, answered, by_kind = set(), set(), {}
        for q in questions:
            scope = q.get('scope') or {}
            kind = groups.get(scope.get('operation'))
            if not kind:
                continue
            key = (scope['symbol'],scope['timeframe'])
            stats = by_kind.setdefault(kind,Counter())
            stats['requested'] += 1
            if kind != 'broad_formula':
                attempted.add(key)
            if q['status']=='ANSWERED' and q.get('evidence_ids'):
                stats['answered'] += 1
                if kind != 'broad_formula':
                    answered.add(key)
            disposition = dispositions.get(q['question_id'],{}).get('resolution')
            if disposition:
                stats[disposition.lower()] += 1
        coverage = {**coverage, 'detailed_investigation':{
            'attempted_contract_timeframes':len(attempted),
            'answered_contract_timeframes':len(answered),
            'answered_by_timeframe':dict(Counter(tf for _,tf in answered)),
            'inquiries_by_kind':{kind:dict(counts) for kind,counts in by_kind.items()}}}
    report = {'schema_version': 'openbot.market-research.d82.v1', 'run_id': run_id, 'as_of': as_of,
            'state': state, 'failure': failure, 'scope': coverage, 'market_context': market_context,
            **({'failure_diagnostic': diagnostic} if diagnostic else {}),
            **({'checkpoint_diagnostic': checkpoint_diagnostic} if checkpoint_diagnostic else {}),
            **({'overview': overview_ref} if overview_ref else {}),
            'external_context': contribution,
            **({'finalization_reason': finalization_reason} if finalization_reason else {}),
            'assessments': assessments, 'question_dispositions': dispositions, 'completion_gaps': gaps,
            'market_context_evidence_ids': context, 'findings': selected, 'reconciliation': reconciliations,
            'requests': requests, 'questions': questions, 'rejections': rejections,
            'evidence_access': {'available': sorted(index.items), 'examined': sorted(examined),
                                'exposed': sorted(exposed), 'requested': sorted(requested),
                                'unexamined': sorted(index.items.keys() - examined)},
            'evidence': {**index.items, **contextual_index.items}, 'trade_authorization': False}

    return date_remaining_findings(report, as_of)


def date_remaining_findings(report, as_of):
    from .revalidation import changed_research_dependencies

    # A later wall-clock sample cannot go behind observations the run has
    # already received or make a previously dated dependency fresh again.
    as_of = max(as_of, report['as_of'], key=utc)
    frozen_replays = set()
    for record in report.get('reconciliation', ()):
        if frozen_replay_refresh(record.get('refresh', ())):
            frozen_replays.add(record['finding_id'])
    for finding in report['findings']:
        changed = changed_research_dependencies(finding, report['evidence'], as_of)
        finding['freshness'] = _current_freshness(changed)
        # Frozen replay retains dated findings in its own observation scope.
        # Live findings still require current evidence wherever refresh was needed.
        if (changed and (finding['id'] not in frozen_replays or finding['freshness'] != 'DATED_CONTEXT')
                and finding['status'] in ('SUPPORTED', 'CONDITIONAL')):
            _record_completion_gap(report, 'CURRENT_FINDING_UNVERIFIED:' + finding['id'])
    for context in report.get('market_context', ()):
        changed = changed_research_dependencies(context, report['evidence'], as_of)
        context['freshness'] = _context_freshness(context, changed)
        if changed:
            _record_completion_gap(report, 'CURRENT_MARKET_CONTEXT_UNVERIFIED')
    if 'external_context' in report:
        contribution = report['external_context']
        contribution['freshness'] = {
            key: external_context.freshness(row['payload'], as_of)
            for key, row in report['evidence'].items() if row['kind'] == external_context.KIND}
    report['as_of'] = as_of
    return report


def _record_completion_gap(report, gap):
    gaps = report.setdefault('completion_gaps', [])
    if gap not in gaps:
        gaps.append(gap)
    if report['state'] in ('COMPLETE', 'COMPLETE_EMPTY'):
        report['state'] = 'INCOMPLETE'
