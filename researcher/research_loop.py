"""One evidence-bound conversation over the ordinary market scanner."""
import re
from collections import Counter
from decimal import Decimal, DecimalException

from .contracts import ContractError, digest, encode, utc
from . import external_context
from .research import fact_id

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


def require(condition, reason):
    if not condition:
        raise ContractError(reason)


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
                           'external_context', 'finalize'}
            and all(isinstance(reply.get(k, []), list) for k in arrays)
            and type(reply.get('finalize', False)) is bool
            and (any(reply.get(k) for k in arrays) or 'context' in reply or
                 'external_context' in reply or reply.get('finalize')),
            'RESEARCH_REPLY_CONTRACT')
    return reply


class EvidenceIndex:
    def __init__(self):
        self.items = {}

    def add(self, kind, symbol, timeframe, cutoff, payload, *, evidence_id=None,
            numbers=None, dependencies=(), nominated=False, valid_until=None,
            qualification=None, available_at=None, point_route=None):
        evidence_id = evidence_id or fact_id(kind, symbol, timeframe, cutoff, payload)
        item = {'id': evidence_id, 'kind': kind, 'symbol': symbol, 'timeframe': timeframe,
                'cutoff': cutoff, 'payload': payload, 'numbers': numbers or {},
                'depends_on': sorted(set(dependencies)), 'nominated': nominated,
                'valid_until': valid_until, 'qualification': qualification or ('QUALIFIED' if numbers else 'DESCRIPTIVE'),
                'available_at': available_at, 'point_route': point_route}
        previous = self.items.setdefault(evidence_id, item)
        require(previous == item, 'RESEARCH_EVIDENCE_ID_COLLISION')
        return evidence_id

    def inspect(self, question, capacity):
        require(isinstance(question, dict) and
                set(question) <= {'ids', 'symbol', 'timeframe', 'kind', 'nominated',
                                  'after', 'page_bytes'}, 'RESEARCH_INSPECT_CONTRACT')
        ids = question.get('ids')
        size = question.get('page_bytes', 12_000)
        require(type(size) is int and 0 < size <= PACKET_BYTES, 'RESEARCH_PAGE_CAPACITY')
        if ids is not None:
            require(isinstance(ids, list) and all(isinstance(v, str) and v in self.items for v in ids),
                    'RESEARCH_EVIDENCE_UNKNOWN')
        filters = {k: v for k, v in question.items() if k in ('symbol', 'timeframe', 'kind', 'nominated')}
        require(all(isinstance(v, str) if k != 'nominated' else type(v) is bool
                    for k, v in filters.items()), 'RESEARCH_INSPECT_CONTRACT')
        chosen = [key for key in (dict.fromkeys(ids) if ids is not None else sorted(self.items))
                  if all(self.items[key][k] == v for k, v in filters.items())]
        if question.get('after') is not None:
            require(question['after'] in chosen, 'RESEARCH_CURSOR_UNKNOWN')
            chosen = chosen[chosen.index(question['after']) + 1:]
        rows, details = [], []
        used = 0
        for key in chosen:
            row = self.items[key]
            length = len(encode(row, compact=True).encode())
            if not rows and length > min(size, capacity):
                details.append({'id': key, 'bytes': length})
                rows.append({k: v for k, v in row.items() if k not in ('payload', 'numbers', 'depends_on')})
                break
            if used + length > min(size, capacity):
                break
            rows.append(row)
            used += length
        return {'items': rows, 'remaining': len(chosen) - len(rows),
                'after': rows[-1]['id'] if rows and len(rows) < len(chosen) else None,
                'detail_omitted': details}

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
    require(isinstance(raw, dict) and {'evidence_id', 'field', 'value', 'units'} <= set(raw)
            <= {'evidence_id', 'field', 'value', 'units', 'symbol', 'timeframe'}
            and all(isinstance(raw[k], str) for k in ('evidence_id', 'field', 'units')),
            'RESEARCH_NUMERIC_CONTRACT')
    item = evidence.get(raw['evidence_id'])
    field = item and item['numbers'].get(raw['field'])
    require(field and item['qualification'] == 'QUALIFIED' and field['units'] == raw['units']
            and quantity(field['value']) == quantity(raw['value'])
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
    return {**raw, 'value': field['value'], 'symbol': item['symbol'],
            'timeframe': item['timeframe'], 'cutoff': item['cutoff'],
            'available_at': item['available_at'], 'qualification': item['qualification'],
            'temporal_use': 'HISTORICAL' if historical else 'CURRENT'}


def prose(value, claims=(), symbol='', symbols=()):
    require(isinstance(value, str) and bool(value.strip()), 'RESEARCH_TEXT_REQUIRED')
    scrubbed = MARKER.sub('', value)
    for name in {symbol, *symbols} - {''}:
        scrubbed = re.sub(r'(?<!\w)' + re.escape(name) + r'(?!\w)', '', scrubbed, flags=re.I)
    scrubbed = re.sub(r'\b(?:M(?:0[1-9]|[12][0-9]|3[0-3])|F[1-9]|15M|1H|4H)\b', '', scrubbed, flags=re.I)
    require(not NUMBER.search(scrubbed) and not re.search(r'\{number:', scrubbed)
            and not (claims and re.search(r'\b(?:probabilit\w*|odds)\b.*\{number:', value, flags=re.I)),
            'RESEARCH_UNBOUND_NUMERIC_PROSE')

    def substitute(match):
        token = match[1]
        require(len(token) < 10 and int(token) < len(claims), 'RESEARCH_NUMERIC_BINDING')
        claim = claims[int(token)]
        label = f"{claim['symbol']} {claim['timeframe'].upper()} {claim['field']}"
        if claim['temporal_use'] == 'HISTORICAL':
            label = f"historical {label} at {claim['cutoff'] or claim['available_at']}"
        return f"{claim['value']} {claim['units']} ({label})"

    return MARKER.sub(substitute, ' '.join(value.split()))


def scenario(raw, visible, evidence, claims, scope, as_of):
    if raw is None:
        return {'status': 'UNKNOWN'}
    required = {'method', 'basis', 'low_multiple', 'high_multiple', 'horizon_bars', 'assumptions'}
    require(isinstance(raw, dict) and required <= set(raw) <= required | {'rationale'}
            and raw['method'] in {'HISTORICAL_RANGE_SCENARIO', 'EVIDENCE_SCALED_SCENARIO'},
            'RESEARCH_SCENARIO_CONTRACT')
    require(isinstance(raw['basis'], dict) and raw['basis'].get('evidence_id') in visible,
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
            'assumptions': prose(raw['assumptions'], claims, scope[0]),
            'rationale': prose(raw['rationale'], claims, scope[0]) if 'rationale' in raw else None,
            'low_multiple': str(low), 'high_multiple': str(high),
            'low': str(quantity(basis['value']) * low), 'high': str(quantity(basis['value']) * high),
            'units': basis['units'], 'horizon_bars': raw['horizon_bars'], 'timeframe': scope[1]}


def validate_finding(raw, visible, members, as_of, *, evidence=None):
    evidence = evidence if evidence is not None else visible
    fields = {'id', 'symbol', 'timeframe', 'status', 'priority', 'structure', 'maturity',
              'direction', 'trigger', 'invalidation', 'rival', 'uncertainty', 'support',
              'contradiction', 'facts', 'scenario', 'room_evidence_id', 'method'}
    require(isinstance(raw, dict) and fields <= set(raw) <= fields | {'historical', 'candidate_evidence_id'},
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
    require(set(historical) <= set(support + contradiction), 'RESEARCH_HISTORICAL_CITATION')
    require(not set(support) & set(contradiction), 'RESEARCH_CITATION_CONFLICT')
    require(isinstance(raw['facts'], list), 'RESEARCH_NUMERIC_CONTRACT')
    claims = []
    for fact in raw['facts']:
        require(isinstance(fact, dict) and isinstance(fact.get('evidence_id'), str)
                and fact['evidence_id'] in visible, 'RESEARCH_NUMERIC_BINDING')
        item = evidence[fact['evidence_id']]
        if (item['symbol'], item['timeframe']) != (symbol, tf):
            require(fact.get('symbol') == item['symbol'] and fact.get('timeframe') == item['timeframe'],
                    'RESEARCH_NUMERIC_COMPARISON_SCOPE')
        claims.append(numeric_claim(fact, evidence, as_of=as_of, historical=fact['evidence_id'] in historical))
    forecast = scenario(raw['scenario'], visible, evidence, claims, (symbol, tf), as_of)
    room_id = raw['room_evidence_id']
    candidate = raw.get('candidate_evidence_id')
    room = None
    if room_id is not None:
        require(isinstance(room_id, str) and room_id in visible and isinstance(candidate,str) and candidate in support
                and candidate not in historical and evidence[candidate]['kind'] == 'CANDIDATE'
                and evidence[room_id]['kind'] == 'STRUCTURAL_ROOM', 'RESEARCH_ROOM_BINDING')
        room_record = evidence[room_id]
        room = room_record['payload']
        require((room_record['symbol'], room_record['timeframe']) == (symbol, tf)
                and room['candidate_id'] == candidate and room['direction'] == raw['direction']
                and room['reference_id'] == evidence[candidate]['payload']['reference_id']
                and (raw['method'] is None or raw['method'] in (*room['methods'], room['family']))
                and room['status'] in ('ROOM_OBSERVED','ROOM_EXHAUSTED')
                and room['price_scope'] in ('CURRENT_POINT','LATEST_CLOSED_CUTOFF')
                and room.get('first_obstacle_id') in room_record['depends_on'],
                'RESEARCH_ROOM_BINDING')
    active = raw['status'] in ('SUPPORTED', 'CONDITIONAL')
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
                    and evidence[i]['payload'].get('qualification') == 'QUALIFIED_SOURCE_SCOPE'
                    and i not in historical for i in support), 'RESEARCH_METHOD_SUPPORT_REQUIRED')
    ids = list(dict.fromkeys([*support, *contradiction, *(f['evidence_id'] for f in claims),
                             *([forecast['basis']['evidence_id']] if raw['scenario'] else []),
                             *([room_id] if room_id else [])]))
    narrative = {k: prose(raw[k], claims, symbol, symbols=members) for k in
                 ('structure', 'trigger', 'invalidation', 'rival', 'uncertainty')}
    return {**raw, **narrative, 'support': support, 'contradiction': contradiction, 'facts': claims,
            'historical': historical,
            'scenario': forecast, 'evidence_ids': ids, 'accepted_as_of': as_of,
            'analytical_historical_ids': [forecast['basis']['evidence_id']] if raw['scenario'] and
            forecast['basis']['evidence_id'] not in (set(support + contradiction) | {
                claim['evidence_id'] for claim in claims if claim['temporal_use']=='CURRENT'}) else [],
            'room': room if room is not None else {'status': 'UNKNOWN'}}


def run_research(*, run_id, index, members, coverage, context, clock, remaining, exchange,
                 investigate, refresh, checkpoint=None, reserve=PUBLICATION_RESERVE_SECONDS,
                 rolling_context=None):
    """The same request shape supports exploration, testing, revision and finalization."""
    from .revalidation import changed_research_dependencies

    exposed, examined, findings = set(context), set(), {}
    requests, questions, rejections, reconciliations = [], [], [], []
    requested, refreshed, question_ids = set(), {}, set()
    feedback, market_context, prepared = [], [], set()
    assessments, dispositions = {}, {}
    rolling_status, carried = rolling_context or ('EMPTY', {})
    context_rows, context_result = {}, None
    contribution = {'status': 'NOT_SUBMITTED', 'evidence_ids': []}
    obligations = coverage.get('assessment_obligations', {})
    reconciling = False
    delivery_reserve = min(reserve, DELIVERY_RESERVE_SECONDS)
    def usable_time():
        return remaining() - (delivery_reserve if reconciling else reserve)
    def unresolved_questions():
        interpretations = {*[i for f in findings.values() for i in f['evidence_ids']],
                           *[i for f in market_context for i in f['evidence_ids']],
                           *[i for row in assessments.values() for i in row['evidence_ids']]}
        return [q['question_id'] for q in questions if q.get('essential', True)
                and q['question_id'] not in dispositions and
                (q['status'] != 'ANSWERED' or not set(q['evidence_ids']) & interpretations)]

    state, failure = 'INCOMPLETE', None
    while usable_time() > 0:
        revision = fact_id(run_id, sorted(index.items))
        stage = 'RESEARCH_' + fact_id(run_id, len(requests), revision)[:32]
        compact_scope = {**coverage, 'price_coverage': {
            tf: {**row, 'exceptions': dict(Counter(x['reason'] for x in row.get('exceptions', {}).values()))}
            for tf, row in coverage.get('price_coverage', {}).items()},
            'assessment_obligations': {key: {k:v for k,v in row.items() if k != 'lead_symbols'}
                                       for key,row in obligations.items()}}
        body = {'schema_version': REQUEST, 'stage': stage, 'run_id': run_id, 'revision': revision,
                'request_id': stage, 'as_of': clock(), 'index': index.summary(), 'coverage': compact_scope,
                'market_context': [index.items[i] for i in context], 'feedback': feedback,
                'accepted_assessments': sorted(assessments),
                'findings': {key: {'status': row['status'], 'freshness': row.get('freshness'),
                                   'priority': row['priority'], 'evidence_ids': row['evidence_ids']}
                             for key, row in findings.items()},
                'trade_authorization': False}
        if carried or context_rows or context_result or rolling_status == 'UNAVAILABLE':
            body['external_context'] = {
                'rolling_status': rolling_status, 'last_submission': context_result,
                'items': {key: {**row, 'freshness': external_context.freshness(row, body['as_of'])}
                          for key, row in {**carried, **context_rows}.items()}}
            # Optional context cannot consume the bytes reserved for the existing interaction.
            if len(encode(body, compact=True).encode()) + 128 >= PACKET_BYTES:
                del body['external_context']
        request = {**body, 'material_sha256': digest(encode(body, compact=True).encode())}
        try:
            require(len(encode(request, compact=True).encode()) < PACKET_BYTES,
                    'RESEARCH_MODEL_PACKET_CAPACITY')
            received = exchange(request, usable_time())
            if isinstance(received, tuple):
                received, response_digest = received
            else:
                response_digest = digest(encode(received, compact=True).encode())
            reply = validate_reply(received, request)
        except ContractError as error:
            failure = str(error)
            if failure in ('FILE_STAGE_TIMEOUT', 'RUN_ABSOLUTE_RUNTIME_LIMIT', 'RUNNER_CANCELLATION_REQUESTED'):
                state = 'INTERRUPTED'
            elif not requests:
                state = 'FAILED'
            break
        if remaining() <= 0:
            state, failure = 'INTERRUPTED', 'RUN_ABSOLUTE_RUNTIME_LIMIT'
            break
        requests.append({'id': stage, 'revision': revision, 'material_sha256': request['material_sha256'],
                         'response_sha256': response_digest})
        exposed.update(prepared)
        prepared = set()
        visible = {key: index.items[key] for key in exposed}
        errors, feedback = [], []
        if 'external_context' in reply:
            try:
                eligible_context = {key: row for key, row in {**carried, **context_rows}.items()
                                    if key in request.get('external_context', {}).get('items', {})}
                revised, rows = external_context.accept(reply['external_context'], eligible_context,
                                                        clock(), stage)
                combined = {**context_rows, **rows}
                require(len(encode(combined, compact=True).encode()) <= external_context.MAX_BYTES,
                        'EXTERNAL_CONTEXT_CAPACITY')
                context_rows, contribution = combined, revised
                context_result = 'ACCEPTED'
            except (ContractError, ValueError, TypeError, OverflowError):
                context_result = 'REJECTED'
        for row in reply.get('assessments', []):
            try:
                require(isinstance(row, dict) and set(row) == {'scope','evidence_ids','interpretation'}
                        and isinstance(row['scope'], str) and row['scope'] in obligations,
                        'RESEARCH_ASSESSMENT_CONTRACT')
                branch = obligations[row['scope']]
                ids = citations(row['evidence_ids'], visible)
                require(branch['id'] in ids and all(set(ids) & set(witnesses)
                        for witnesses in branch.get('branches', {}).values() if witnesses),
                        'RESEARCH_ASSESSMENT_NEEDS_WITNESSES')
                if branch.get('lead_count'):
                    require(any(index.items[i]['kind'] in ('HISTORY','METHOD','CANDIDATE')
                                and index.items[i]['timeframe'] == row['scope']
                                and index.items[i]['symbol'] in branch['lead_symbols'] for i in ids),
                            'RESEARCH_ASSESSMENT_NEEDS_SELECTIVE_INVESTIGATION')
                assessments[row['scope']] = {**row, 'evidence_ids': ids,
                                               'interpretation': prose(row['interpretation'], symbols=members)}
                examined.update(ids)
            except ContractError as error:
                errors.append({'action':'ASSESSMENT', 'scope':row.get('scope') if isinstance(row,dict) else None,
                               'reason':str(error)})
        for row in reply.get('dispositions', []):
            try:
                require(isinstance(row, dict) and set(row) == {'question_id','resolution','reason','evidence_ids'}
                        and isinstance(row['question_id'], str)
                        and any(q['question_id'] == row['question_id'] for q in questions)
                        and row['resolution'] in ('RESOLVED_BY_ALTERNATE','WITHDRAWN_NOT_DECISION_CHANGING'),
                        'RESEARCH_QUESTION_DISPOSITION_CONTRACT')
                ids = citations(row['evidence_ids'], visible)
                target = next(q for q in questions if q['question_id'] == row['question_id'])
                subject = target.get('scope', {})
                require(ids and all(visible[i]['qualification'] == 'QUALIFIED' for i in ids)
                        and any(visible[i]['symbol'] == subject.get('symbol') and
                                visible[i]['timeframe'] in (subject.get('timeframe'),'CURRENT') for i in ids),
                        'RESEARCH_QUESTION_DISPOSITION_EVIDENCE')
                dispositions[row['question_id']] = {**row, 'evidence_ids':ids,
                                                    'reason':prose(row['reason'], symbols=members)}
                examined.update(ids)
            except ContractError as error:
                errors.append({'action':'DISPOSITION', 'reason':str(error)})
        try:
            examined.update(citations(reply.get('examined', []), visible))
        except ContractError as error:
            errors.append({'action': 'EXAMINED', 'reason': str(error)})
        for raw in reply.get('findings', []):
            try:
                entry = validate_finding(raw, visible, members, clock(), evidence=index.items)
                original = findings.get(entry['id'])
                require(original is None or (original['symbol'], original['timeframe']) ==
                        (entry['symbol'], entry['timeframe']), 'RESEARCH_FINDING_ID_COLLISION')
                findings[entry['id']] = entry
                examined.update(entry['evidence_ids'])
            except ContractError as error:
                key = raw.get('id') if isinstance(raw, dict) else None
                errors.append({'action': 'FINDING', 'id': key, 'reason': str(error)})
        if 'context' in reply:
            try:
                require(isinstance(reply['context'], list), 'RESEARCH_CONTEXT_CONTRACT')
                revised = []
                for row in reply['context']:
                    require(isinstance(row, dict) and {'text','evidence_ids'} <= set(row)
                            <= {'text','evidence_ids','historical'}, 'RESEARCH_CONTEXT_CONTRACT')
                    cites = citations(row['evidence_ids'], visible)
                    historical = citations(row.get('historical', []), visible)
                    require(cites and set(historical) <= set(cites), 'RESEARCH_CITATION_UNKNOWN')
                    revised.append({'text': prose(row['text'], symbols=members), 'evidence_ids': cites,
                                    'historical': historical, 'accepted_as_of': clock()})
                    examined.update(cites)
                market_context = revised
            except (KeyError, TypeError, ContractError):
                errors.append({'action': 'CONTEXT', 'reason': 'RESEARCH_CONTEXT_CONTRACT'})
        for question in reply.get('investigate', []):
            try:
                qid = question.get('id') if isinstance(question, dict) else None
                require(isinstance(qid, str) and qid and qid not in question_ids,
                        'RESEARCH_QUESTION_ID_INVALID_OR_DUPLICATE')
                answer = investigate(question, index, remaining=usable_time)
                question_ids.add(qid)
                questions.append(answer)
                requested.update(answer.get('evidence_ids', ()))
                feedback.append({'question': answer})
            except ContractError as error:
                errors.append({'action': 'INVESTIGATE', 'reason': str(error)})
        for question in reply.get('inspect', []):
            try:
                free = PACKET_BYTES // 2 - len(encode(feedback, compact=True).encode())
                require(free > 1024, 'RESEARCH_MODEL_PACKET_CAPACITY')
                page = index.inspect(question, free)
                requested.update(row['id'] for row in page['items'])
                prepared.update(row['id'] for row in page['items'] if 'payload' in row)
                feedback.append({'inspection': page})
            except ContractError as error:
                errors.append({'action': 'INSPECT', 'reason': str(error)})
        revise = False
        if reply.get('finalize'):
            reconciling = True
            now = clock()
            for finding in [*findings.values(), *market_context]:
                changed = changed_research_dependencies(finding, index.items, now)
                finding['freshness'] = 'DATED_CONTEXT' if changed else 'CURRENT'
                if not changed or finding.get('status') in ('REJECTED', 'UNKNOWN'):
                    continue
                results = []
                for scope in sorted(changed):
                    if scope not in refreshed:
                        refreshed[scope] = refresh(scope, index, remaining=usable_time)
                        revise |= refreshed[scope].get('status') == 'ANSWERED'
                    results.append(refreshed[scope])
                record = {'finding_id': finding.get('id'), 'changed_dependencies': list(changed.values()),
                          'refresh': results}
                reconciliations.append(record)
                feedback.append({'reconciliation': record})
        rejections.extend(errors)
        if errors:
            feedback.append({'rejections': errors})
        if checkpoint:
            checkpoint({'run_id': run_id, 'revision': fact_id(run_id, sorted(index.items)),
                        'requests': requests, 'findings': list(findings.values()), 'questions': questions,
                        'market_context': market_context, 'assessments': assessments,
                        'question_dispositions': dispositions, 'reconciliation': reconciliations,
                        'evidence': {key: index.items[key] for key in examined | requested},
                        'rejections': rejections})
        if reply.get('finalize') and not (errors or revise or reply.get('inspect') or reply.get('investigate')):
            active = [f for f in findings.values() if f['status'] in ('SUPPORTED', 'CONDITIONAL')]
            if (coverage.get('acquisition_complete') is True and obligations and assessments.keys() == obligations.keys()
                    and not unresolved_questions() and market_context
                    and all(f['freshness'] == 'CURRENT' for f in [*active, *market_context])
                    and any(index.items[i]['qualification'] == 'QUALIFIED' and i not in row['historical']
                            for row in market_context for i in row['evidence_ids'])):
                state = 'COMPLETE' if active else 'COMPLETE_EMPTY'
            break
    else:
        state, failure = 'INTERRUPTED', 'RESEARCH_FINALIZATION_RESERVE'
    as_of = clock()
    selected = sorted(findings.values(), key=lambda f: (f['status'] in ('UNKNOWN', 'REJECTED'),
                                                        f['priority'], f['id']))
    gaps = []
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
    report = {'schema_version': 'openbot.market-research.d82.v1', 'run_id': run_id, 'as_of': as_of,
            'state': state, 'failure': failure, 'scope': coverage, 'market_context': market_context,
            'external_context': contribution,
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
    for finding in report['findings']:
        changed = changed_research_dependencies(finding, report['evidence'], as_of)
        finding['freshness'] = 'DATED_CONTEXT' if changed else 'CURRENT'
        if changed and finding['status'] in ('SUPPORTED', 'CONDITIONAL') and report['state'] == 'COMPLETE':
            report['state'] = 'INCOMPLETE'
    for context in report.get('market_context', ()):
        changed = changed_research_dependencies(context, report['evidence'], as_of)
        context['freshness'] = 'DATED_CONTEXT' if changed else (
            'SNAPSHOT_CONTEXT' if set(context['evidence_ids']) <= set(context.get('historical', ())) else 'CURRENT')
        if changed and report['state'] in ('COMPLETE', 'COMPLETE_EMPTY'):
            report['state'] = 'INCOMPLETE'
    if 'external_context' in report:
        contribution = report['external_context']
        contribution['freshness'] = {
            key: external_context.freshness(row['payload'], as_of)
            for key, row in report['evidence'].items() if row['kind'] == external_context.KIND}
    report['as_of'] = as_of
    return report
