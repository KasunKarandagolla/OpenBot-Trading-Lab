"""Evidence-bound planning and comparison for the two required AI stages."""
from dataclasses import asdict, dataclass
from collections import Counter, defaultdict, deque
from copy import deepcopy
from decimal import Decimal
import re
from time import monotonic

from .agent_review import AGENT, _material, parse_reply
from . import ai_view
from .contracts import ContractError, digest, encode, utc
from .handoff import ALLOWED_QUESTIONS
from .native_handoff import (COMPACT_PAGES, MAX_EVIDENCE_PAGES, COMPACT_SUBMISSION_POLICY,
    STAGE_BOUND_PAGE_COMMANDS)
from .research import fact_id
from .settings import ROOT

REQUEST = 'openbot.ai-research.request.v1'
REPLY = 'openbot.ai-research.reply.v1'
INLINE = 'INLINE_AI_CORE_V1'
MAX_BRIEF_BYTES = 42000
OFFLINE_TRIAL_BYTES = 50000
OFFLINE_TRIAL = 'OFFLINE_50000_BYTE_FRAMING_V1'
NATIVE_SHORTLIST_MAX_BYTES = 50000
NATIVE_SHORTLIST_BUDGET = 'NATIVE_SHORTLIST_INPUT_V1'
DISCOVERY = 'DISCOVERY'
FINAL = 'SHORTLIST'
REVALIDATION = 'REVALIDATION'
FINAL_STAGES = frozenset({FINAL, REVALIDATION})
FILE_TRANSPORT = 'FILE_EXCHANGE_V1'
FILE_SHORTLIST_BUDGET = 'FILE_SHORTLIST_INPUT_V1'
PARTIAL_SHORTLIST_POLICY = 'VALIDATED_SUBSET_V1'
GUIDANCE = ROOT / '.agents/skills/market-research-review/ai-core.md'
# These are approved questions about a method's evidence. The registry still
# determines implementation/fidelity and no method obtains a live certificate.
METHOD_FAMILIES = {
    'M01': '12345689', 'M02': '124589', 'M03': '124567', 'M04': '2456',
    'M05': '4569', 'M06': '1459', 'M07': '145', 'M08': '1379', 'M09': '459',
    'M10': '1467', 'M11': '17', 'M12': '2456', 'M13': '2456',
    'M14': '245', 'M15': '145', 'M16': '2467', 'M17': '2467', 'M18': '2467',
    'M19': '1678', 'M20': '67', 'M21': '2345789', 'M22': '2345679',
    'M23': '245679', 'M24': '45679', 'M25': '23456789', 'M26': '2389',
    'M27': '789', 'M28': '49', 'M29': '189', 'M30': '123689', 'M31': '389',
}
CLOSED_METHODS = frozenset(f'M{i:02d}' for i in (*range(1, 14), 16, 19, 20, 21, 29, 30))
STAGES = frozenset({'EARLY', 'DEVELOPING', 'APPROACHING_DECISION', 'READY_FOR_DEEP',
    'FAST_WITH_ROOM', 'CONDITIONAL_FOR_DEEP', 'LATE', 'INVALIDATED', 'UNKNOWN'})
DIRECTIONS = frozenset({'BULLISH', 'BEARISH', 'NEUTRAL'})
EXPIRY = frozenset({'NEXT_CLOSED_RESPONSE', 'WITHIN_RESEARCH_HORIZON', 'UNRESOLVED'})
DEEP = frozenset({'READY_FOR_DEEP', 'FAST_WITH_ROOM', 'CONDITIONAL_FOR_DEEP'})
# A typed evidence need names an analytical requirement, not a tool or URL.
# The initiating method/family stays provenance; Python chooses the compatible
# qualified route. These are the needs already implemented by existing sources.
EVIDENCE_NEEDS = {
    'COMPARE_EXECUTED_PARTICIPATION': {'method': 'M22', 'operation': 'orderflow_read',
        'perspective': 'EXECUTED_PARTICIPATION'},
    'COMPARE_RELATIVE_PERFORMANCE': {'method': 'M29', 'operation': 'market_relationships',
        'perspective': 'RELATIVE_BEHAVIOUR'},
    'COMPARE_DERIVATIVES_CONTEXT': {'method': 'M26', 'operation': 'market_derivatives',
        'perspective': 'POSITIONING'},
}
POINT_METHODS = frozenset({'M25', 'M26', 'M27', 'M29'})
INDIVIDUAL_INTERPRETATION_POLICY = 'CITED_ANALYTICAL_SUMMARY_V1'
RIVAL_VERDICTS = frozenset({'LEADING_SUPPORTED', 'RIVAL_STRONGER', 'UNRESOLVED',
                            'NO_MATERIAL_RIVAL'})
INVESTIGATION_POLICIES_V3 = frozenset({'AI_INTERPRETATION_V3'})
INVESTIGATION_POLICIES_V4 = frozenset({'AI_INTERPRETATION_V4'})
INVESTIGATION_POLICIES = frozenset({'M05_RECLAIM_V1', 'M05_SEQUENCE_V2',
                                    *INVESTIGATION_POLICIES_V3, *INVESTIGATION_POLICIES_V4})
RICH_INVESTIGATION_POLICIES = INVESTIGATION_POLICIES_V3 | INVESTIGATION_POLICIES_V4


@dataclass(frozen=True)
class Limits:
    max_native_tasks: int = 2
    max_provider_attempts: int = 2 * (MAX_EVIDENCE_PAGES + 1)
    max_input_bytes: int = MAX_BRIEF_BYTES
    max_broad_rows: int = 36
    max_questions: int = 6
    max_cards: int = 10
    deadline_seconds: int = 1200
    absolute_runtime_seconds: int = 3600
    freshness_seconds: int = 600
    max_native_shortlist_input_bytes: int | None = None
    file_max_input_bytes: int = 180000
    file_max_broad_rows: int = 400
    file_max_cards: int = 40
    file_max_questions: int = 8
    file_stage_seconds: int = 900

    def __post_init__(self):
        maximum = (2, 2 * (MAX_EVIDENCE_PAGES + 1), MAX_BRIEF_BYTES, 100, 12, 12, 1200, 3600, 600)
        values = asdict(self)
        file_bytes = values.pop('file_max_input_bytes')
        file_rows = values.pop('file_max_broad_rows')
        file_cards = values.pop('file_max_cards')
        file_questions = values.pop('file_max_questions')
        file_stage = values.pop('file_stage_seconds')
        shortlist = values.pop('max_native_shortlist_input_bytes')
        if (any(type(v) is not int or not 0 < v <= cap
                for v, cap in zip(values.values(), maximum, strict=True))
                or any(type(v) is not int or not 0 < v <= cap for v, cap in
                       ((file_bytes, 240000), (file_rows, 1000), (file_cards, 60), (file_questions, 12)))
                or type(file_stage) is not int or not 0 < file_stage <= 1200
                or shortlist is not None and (type(shortlist) is not int
                    or not 0 < shortlist <= NATIVE_SHORTLIST_MAX_BYTES)):
            raise ContractError('AGENT_INPUT_SIZE')


@dataclass(frozen=True)
class Opportunity:
    row_id: str
    family: str
    method: str
    direction: str
    stage: str
    support: tuple[str, ...]
    contradiction: tuple[str, ...]
    rival: str
    question: str
    expiry: str


def _need(test, code='AGENT_REPLY_CONTRACT'):
    if not test:
        raise ContractError(code)


def _choice(value, choices, code='AGENT_REPLY_ADVICE'):
    _need(isinstance(value, str) and value in choices, code)


def _citations(support, contradiction, available):
    for ids in (support, contradiction):
        _need(isinstance(ids, list) and len(ids) <= 4 and all(isinstance(x, str) for x in ids),
              'AGENT_REPLY_CITATION')
        _need(len(set(ids)) == len(ids) and set(ids) <= available, 'AGENT_REPLY_CITATION')
    _need(bool(support) and not set(support).intersection(contradiction), 'AGENT_REPLY_CITATION')


def _advice_text(value, aliases):
    """Keep rationale/falsifier free of numeric claims but allow row citations."""
    if (not isinstance(value, str) or not 0 < len(value.strip()) <= 200
            or not value.isprintable()):
        return False
    remaining = value
    for alias in sorted(aliases, key=len, reverse=True):
        remaining = remaining.replace(alias, '')
    return not any(char.isnumeric() for char in remaining) and any(char.isalpha() for char in remaining)


def _analytical_text(value, aliases, *, minimum=40, maximum=420):
    """Bound free-text interpretation to supplied aliases and no new numbers."""
    if (not isinstance(value, str) or not minimum <= len(value.strip()) <= maximum
            or not value.isprintable()):
        return False
    remaining = value
    for alias in sorted(aliases, key=len, reverse=True):
        remaining = remaining.replace(alias, '')
    return not any(char.isnumeric() for char in remaining) and any(char.isalpha() for char in remaining)


def _validate_market_view(value, citations):
    """Validate the optional Discovery-wide reading against all supplied facts."""
    aliases = set(citations.values())
    _need(isinstance(value, dict) and set(value) == {'reading', 'citations'},
          'AGENT_REPLY_CONTRACT')
    _need(_analytical_text(value['reading'], aliases, minimum=30, maximum=800),
          'AGENT_REPLY_ADVICE')
    _citations(value['citations'], [], aliases)


def _expand_cited_text(value, alias_to_id):
    """Replace compact model aliases with durable evidence IDs in saved text."""
    for alias in sorted(alias_to_id, key=len, reverse=True):
        value = re.sub(r'(?<![A-Za-z0-9_])' + re.escape(alias) + r'(?![A-Za-z0-9_])',
                       '[' + alias_to_id[alias] + ']', value)
    return value


def _canonical_market_view(value, citations):
    alias_to_id = {alias: evidence_id for evidence_id, alias in citations.items()}
    return {'reading': _expand_cited_text(value['reading'], alias_to_id),
            'citations': [alias_to_id[alias] for alias in value['citations']]}


def _discovery_row_rejection(row, supplied, previous):
    """Return a stable row-level rejection without changing the response row."""
    fields=set(Opportunity.__dataclass_fields__)
    if not isinstance(row,dict) or set(row)!=fields:
        return {'code':'AGENT_REPLY_CONTRACT','field':'row_shape'}
    if not isinstance(row['row_id'],str) or row['row_id'] not in supplied:
        return {'code':'AGENT_REPLY_CARD','field':'row_id'}
    if not isinstance(row['method'],str) or row['method'] not in METHOD_FAMILIES:
        return {'code':'AGENT_REPLY_ADVICE','field':'method'}
    if (not isinstance(row['family'],str)
            or row['family'] not in {'F'+f for f in METHOD_FAMILIES[row['method']]}):
        return {'code':'AGENT_REPLY_ADVICE','field':'method_family'}
    if not isinstance(row['direction'],str) or row['direction'] not in DIRECTIONS:
        return {'code':'AGENT_REPLY_ADVICE','field':'direction'}
    if not isinstance(row['stage'],str) or row['stage'] not in STAGES - {'READY_FOR_DEEP','FAST_WITH_ROOM'}:
        return {'code':'AGENT_REPLY_ADVICE','field':'stage'}
    if (not isinstance(row['rival'],str)
            or row['rival'] not in ({'F'+str(i) for i in range(1,10)} | {'NULL','UNKNOWN'})):
        return {'code':'AGENT_REPLY_ADVICE','field':'rival'}
    allowed_questions = ({'VERIFY_METHOD_SEQUENCE', 'CHECK_SOURCE_FIDELITY'}
                         if row['method'] == 'M29' else
                         {'VERIFY_METHOD_SEQUENCE'} if row['method'] in CLOSED_METHODS else
                         {'CHECK_SOURCE_FIDELITY'})
    if not isinstance(row['question'],str) or row['question'] not in allowed_questions:
        return {'code':'AGENT_REPLY_ADVICE','field':'question'}
    if not isinstance(row['expiry'],str) or row['expiry'] not in EXPIRY:
        return {'code':'AGENT_REPLY_ADVICE','field':'expiry'}
    key=(row['row_id'],row['family'],row['method'],row['direction'])
    if key in previous:
        return {'code':'AGENT_REPLY_DUPLICATE_HYPOTHESIS','field':'hypothesis_key'}
    try:
        _citations(row['support'],row['contradiction'],set(supplied[row['row_id']]['citations']))
    except ContractError:
        return {'code':'AGENT_REPLY_CITATION','field':'support_or_contradiction'}
    previous.add(key)
    return None


def _validate_view(reply, request):
    _need(isinstance(reply, dict) and reply.get('schema_version') == ai_view.REPLY
          and 'material_sha256' not in reply and reply.get('stage') == request['stage']
          and isinstance(reply.get('rows'), list))
    labels, citations, assessment, scopes = ai_view.alias_map(request)
    ids = {label: canonical for canonical, label in labels.items()}
    legacy = {**request, 'reply_binding_policy': 'SERVER_BOUND_MATERIAL_V1'}
    envelope = {**reply, 'schema_version': REPLY}
    policy = request.get('individual_interpretation_policy')
    if policy == INDIVIDUAL_INTERPRETATION_POLICY and request['stage'] == DISCOVERY:
        _validate_market_view(reply.get('market_view'), citations)
    if request['stage'] == DISCOVERY:
        fields = (set(Opportunity.__dataclass_fields__) - {'question'}) | {
            'objective', 'rival_direction', 'rationale', 'falsifier'}
        _need(len(reply['rows']) <= request['question_limit'])
        _validate_legacy({**envelope, 'rows': []}, legacy)
        accepted, rejected, previous = [], [], set()
        supplied = {row['id']: row for row in request['evidence']}
        for index, raw in enumerate(reply['rows'], 1):
            error = None
            label = raw.get('row_id') if isinstance(raw, dict) else None
            label = label if isinstance(label, str) else None
            if not isinstance(raw, dict) or set(raw) != fields:
                error = {'code': 'AGENT_REPLY_CONTRACT', 'field': 'row_shape'}
            elif label not in ids:
                error = {'code': 'AGENT_REPLY_CARD', 'field': 'row_id'}
            else:
                rival_direction = 'NULL' if raw['rival_direction'] is None else raw['rival_direction']
                row = dict(raw, row_id=ids[label], rival_direction=rival_direction)
                row_aliases = scopes[row['row_id']]
                if not all(_advice_text(raw[key], row_aliases) for key in ('rationale', 'falsifier')):
                    error = {'code': 'AGENT_REPLY_ADVICE', 'field': 'rationale_or_falsifier'}
                else:
                    try:
                        _choice(rival_direction, DIRECTIONS | {'NULL'})
                        _need(raw['rival'] != 'NULL' or rival_direction == 'NULL', 'AGENT_REPLY_ADVICE')
                        objectives = ai_view.OBJECTIVES
                        investigation_policy = request.get('investigation_reply_policy')
                        if investigation_policy in INVESTIGATION_POLICIES:
                            objectives = objectives | {'TEST_SAME_REFERENCE_RECLAIM'}
                        if investigation_policy in {'M05_SEQUENCE_V2', *RICH_INVESTIGATION_POLICIES}:
                            objectives = objectives | {'TEST_OPPOSING_RESPONSE_AFTER_RECLAIM'}
                        _choice(raw['objective'], objectives)
                        if raw['objective'] in {'TEST_SAME_REFERENCE_RECLAIM','TEST_OPPOSING_RESPONSE_AFTER_RECLAIM'}:
                            origin = supplied[row['row_id']]['citations']
                            _need(row['method'] == 'M05' and row['family'] == 'F4' and isinstance(raw['support'], list) and
                                  sum(origin.get(row_aliases.get(key), {}).get('scope') == 'FROZEN_REFERENCE'
                                      for key in raw['support'] if isinstance(key, str)) == 1,
                                  'AGENT_REPLY_ADVICE')
                        # The initiating family is provenance, not a gate on
                        # compatible evidence. A closed-history question may
                        # request any existing typed evidence need; Python still
                        # chooses the qualified operation and validates scope.
                        if raw['objective'] in EVIDENCE_NEEDS:
                            _need(raw['method'] in CLOSED_METHODS, 'AGENT_REPLY_ADVICE')
                        _need(raw['objective'] != 'CHECK_CURRENT_POINT'
                              or raw['method'] in POINT_METHODS,
                              'AGENT_REPLY_ADVICE')
                        ai_view.normalize_citations(row, row_aliases)
                        # A validated current-point question is a scoped point
                        # observation, not the closed method sequence, even for
                        # a method that also has a closed-history definition.
                        row['question'] = ('CHECK_SOURCE_FIDELITY'
                            if raw['objective'] == 'CHECK_CURRENT_POINT'
                            or not (isinstance(row['method'], str)
                                    and row['method'] in CLOSED_METHODS)
                            else 'VERIFY_METHOD_SEQUENCE')
                        error = _discovery_row_rejection(
                            {key: row[key] for key in Opportunity.__dataclass_fields__}, supplied, previous)
                    except ContractError as exc:
                        error = {'code': str(exc), 'field': 'support_or_contradiction'
                                 if str(exc) == 'AGENT_REPLY_CITATION' else 'objective_or_rival'}
            if error:
                rejected.append({'row_index': index, 'row_id': label, **error})
            else:
                accepted.append(row)
        accepted_reply = {**reply, 'rows': accepted}
        if policy == INDIVIDUAL_INTERPRETATION_POLICY:
            accepted_reply['market_view'] = _canonical_market_view(reply['market_view'], citations)
        return {'reply': accepted_reply, 'accepted': len(accepted),
                'accepted_rows': accepted, 'rejected_rows': rejected}
    if policy == INDIVIDUAL_INTERPRETATION_POLICY:
        for raw in reply['rows']:
            _need(isinstance(raw, dict) and isinstance(raw.get('id'), str)
                  and raw['id'] in ids, 'AGENT_REPLY_CARD')
            canonical = ids[raw['id']]
            _need(_analytical_text(raw.get('summary'), set(scopes[canonical])),
                  'AGENT_REPLY_ADVICE')
            _choice(raw.get('rival_verdict'), RIVAL_VERDICTS)
    investigation_answers = None
    if request.get('investigation_reply_policy') in INVESTIGATION_POLICIES:
        investigation_answers = _validate_investigation_answers(envelope.pop('investigation_answers', []),
                                                                request, assessment)
    rows = []
    for original in reply['rows']:
        _need(isinstance(original, dict), 'AGENT_REPLY_CONTRACT')
        _choice(original.get('id'), ids, 'AGENT_REPLY_CARD')
        row = dict(original, id=ids[original['id']])
        ai_view.normalize_citations(row, scopes[row['id']])
        if policy == INDIVIDUAL_INTERPRETATION_POLICY:
            row['summary'] = _expand_cited_text(
                row['summary'], {alias: evidence_id for evidence_id, alias in citations.items()})
        rows.append(row)
    finding = reply.get('assessment')
    _need(isinstance(finding, dict) and set(finding) == {'finding', 'citations'})
    global_scope = {alias: key for key, alias in citations.items()}
    global_scope.update({alias: key for key, alias in assessment.items()})
    _citations(finding['citations'], [], set(global_scope))
    expanded = [global_scope[key] for key in finding['citations']]
    checked = _validate_legacy({**envelope, 'rows': rows, 'assessment': {**finding, 'citations': expanded}}, legacy)
    checked['reply']['schema_version'] = ai_view.REPLY
    # The reply's contradiction list does not identify its target. Recover
    # explicit attributions from the supplied card while preserving the reply.
    supplied = {card['id']: card for card in request['evidence']}
    attributions = []
    for row in rows:
        card = supplied[row['id']]
        for citation_id in row['contradiction']:
            targets = sorted({h['family'] for h in card.get('rivals', ())
                              if citation_id in h['contradicting_ids']})
            attributions.append({
                'card_id': row['id'], 'citation_id': citation_id,
                'interpretation': row['interpretation'], 'rival': row['rival'],
                'card_reference_id': card['reference']['id'],
                'contradicted_families': targets,
            })
    checked['contradiction_attributions'] = attributions
    if investigation_answers is not None:
        checked['investigation_answers'] = investigation_answers
    return checked


def _validate_investigation_answers(rows, request, aliases):
    """Bind each answer to the actual question and its observed evidence.

    V3 retains the original factual-closure contract. V4 adds the minimum
    non-binary outcomes needed to report a partly answered question, a source
    gap, a future-event requirement or a question that stopped being material.
    """
    policy = request.get('investigation_reply_policy')
    extended = policy in INVESTIGATION_POLICIES_V4
    investigations = {f'Q{index:02}': item for index, item in enumerate(request['investigations'], 1)}
    _need(isinstance(rows, list) and len(rows) <= len(investigations), 'AGENT_REPLY_INVESTIGATION')
    outcomes = {'SUPPORTED', 'CONTRADICTED', 'UNRESOLVED'}
    if extended:
        outcomes |= {'PARTIALLY_ANSWERED', 'UNRESOLVED_SOURCE',
                     'UNRESOLVED_FUTURE', 'NO_LONGER_MATERIAL'}
    answers = {}
    for row in rows:
        fields = {'question_id', 'outcome', 'citation'}
        allowed_fields = (fields | {'explanation'}
                          if policy in RICH_INVESTIGATION_POLICIES else fields)
        _need(isinstance(row, dict) and fields <= set(row) <= allowed_fields,
              'AGENT_REPLY_INVESTIGATION')
        question = row['question_id']
        _choice(question, investigations, 'AGENT_REPLY_INVESTIGATION')
        _need(question not in answers, 'AGENT_REPLY_INVESTIGATION')
        item = investigations[question]
        outcome = row['outcome']
        _choice(outcome, outcomes, 'AGENT_REPLY_INVESTIGATION')
        evidence_id = item.get('evidence_id')
        response_objective = item.get('hypothesis', {}).get(
            'objective') == 'TEST_OPPOSING_RESPONSE_AFTER_RECLAIM'
        test_key = 'response_test' if response_objective else 'reclaim_test'
        expected = (None if response_objective and policy
                    not in {'M05_SEQUENCE_V2', *RICH_INVESTIGATION_POLICIES}
                    else item.get(test_key, {}).get('observed_outcome'))
        result = {'question_id': item['question_id'], 'outcome': outcome,
                  'evidence_id': evidence_id if outcome in {'SUPPORTED', 'CONTRADICTED',
                                                             'PARTIALLY_ANSWERED'} else None}
        if outcome in {'SUPPORTED', 'CONTRADICTED'}:
            _need(evidence_id in aliases and row['citation'] == aliases[evidence_id],
                  'AGENT_REPLY_INVESTIGATION')
            if expected != outcome:
                observation = item.get('observation')
                observation = observation if isinstance(observation, dict) else {}
                value = observation.get('value') or {}
                _need(policy in RICH_INVESTIGATION_POLICIES
                      and expected is None and item.get('status') == 'VERIFIED_SOURCE_OBSERVATION'
                      and item.get('hypothesis', {}).get('objective') not in
                          {'TEST_SAME_REFERENCE_RECLAIM', 'TEST_OPPOSING_RESPONSE_AFTER_RECLAIM'}
                      and item.get('reference_correspondence') == 'SAME_REFERENCE'
                      and observation.get('complete') is True and observation.get('qualification') == 'QUALIFIED'
                      and isinstance(value, dict) and value.get('scope') == 'COMPLETE_SELECTED_METHOD_VALUE'
                      and _advice_text(row.get('explanation'), set(aliases.values())),
                      'AGENT_REPLY_INVESTIGATION')
                result.update(outcome='AI_INTERPRETED_' + outcome,
                              interpretation_kind='MODEL_INTERPRETATION_NOT_DETERMINISTIC_CERTIFICATION',
                              explanation=row['explanation'])
        elif outcome == 'PARTIALLY_ANSWERED':
            _need(extended and evidence_id in aliases and row['citation'] == aliases[evidence_id],
                  'AGENT_REPLY_INVESTIGATION')
            _need(item.get('reference_correspondence') == 'SAME_REFERENCE'
                  and (isinstance(item.get('observation'), dict)
                       or isinstance(item.get('context_observation'), dict))
                  and _advice_text(row.get('explanation'), set(aliases.values())),
                  'AGENT_REPLY_INVESTIGATION')
            result.update(evidence_id=evidence_id, outcome='AI_INTERPRETED_PARTIALLY_ANSWERED',
                          interpretation_kind='MODEL_INTERPRETATION_NOT_DETERMINISTIC_CERTIFICATION',
                          explanation=row['explanation'])
        elif outcome in {'UNRESOLVED_SOURCE', 'UNRESOLVED_FUTURE', 'NO_LONGER_MATERIAL'}:
            _need(extended and row['citation'] is None
                  and _advice_text(row.get('explanation'), set(aliases.values())),
                  'AGENT_REPLY_INVESTIGATION')
            result.update(evidence_id=None, reason=outcome, explanation=row['explanation'])
        else:
            _need(row['citation'] is None, 'AGENT_REPLY_INVESTIGATION')
            if row.get('explanation') is not None:
                _need(extended and _advice_text(row['explanation'], set(aliases.values())),
                      'AGENT_REPLY_INVESTIGATION')
                result['explanation'] = row['explanation']
        answers[question] = result
    return [answers.get(question, {'question_id': item['question_id'], 'outcome': 'UNRESOLVED',
                                    'evidence_id': None})
            for question, item in investigations.items()]


def validate(reply, request):
    from .research_loop import REQUEST, validate_reply
    if request.get('schema_version') == REQUEST:
        return validate_reply(reply, request)
    if 'model_view' in request:
        _need(request['model_view'] == ai_view.VIEW)
        return _validate_view(reply, request)
    return _validate_legacy(reply, request)


def _validate_legacy(reply, request):
    keys = {'schema_version', 'stage', 'rows', 'trade_authorization'}
    if request.get('reply_binding_policy') != 'SERVER_BOUND_MATERIAL_V1':
        keys.add('material_sha256')
    if request['stage'] in FINAL_STAGES:
        keys.add('assessment')
    elif (request.get('individual_interpretation_policy') == INDIVIDUAL_INTERPRETATION_POLICY
          and request['stage'] == DISCOVERY):
        keys.add('market_view')
    _need(isinstance(reply, dict) and set(reply) == keys
        and reply['schema_version'] == REPLY and reply['stage'] == request['stage']
        and (request.get('reply_binding_policy') == 'SERVER_BOUND_MATERIAL_V1'
             or reply['material_sha256'] == request['material_sha256'])
        and reply['trade_authorization'] is False and isinstance(reply['rows'], list))
    if (request.get('individual_interpretation_policy') == INDIVIDUAL_INTERPRETATION_POLICY
            and request['stage'] == DISCOVERY and 'model_view' not in request):
        allowed = {key: key for item in request['evidence'] for key in item['citations']}
        _validate_market_view(reply['market_view'], allowed)
    supplied = {row['id']: row for row in request['evidence']}
    previous = set()
    if request['stage'] == DISCOVERY:
        _need(len(reply['rows']) <= request['question_limit'])
        accepted=[];rejected=[]
        for index,row in enumerate(reply['rows'],1):
            reason=_discovery_row_rejection(row,supplied,previous)
            if reason:
                rejected.append({'row_index':index,
                    'row_id':row.get('row_id') if isinstance(row,dict) and isinstance(row.get('row_id'),str) else None,
                    **reason})
            else:
                accepted.append(row)
        return {'reply':reply,'accepted':len(accepted),'accepted_rows':accepted,'rejected_rows':rejected}
    else:
        partial_shortlist = (request['stage'] == FINAL and
            request.get('partial_response_policy') == PARTIAL_SHORTLIST_POLICY)
        _need((len(reply['rows']) <= len(supplied) if partial_shortlist
               else len(reply['rows']) == len(supplied))
              and len(reply['rows']) <= request['card_limit'])
        selected = 0
        summary_policy = (request.get('individual_interpretation_policy')
                          == INDIVIDUAL_INTERPRETATION_POLICY)
        row_fields = {'id', 'interpretation', 'rival', 'stage', 'decision', 'support',
                      'contradiction', 'next_question', 'deciding_factor'}
        if summary_policy:
            row_fields |= {'summary', 'rival_verdict'}
        for row in reply['rows']:
            _need(isinstance(row, dict) and set(row) == row_fields)
            _choice(row['id'], supplied, 'AGENT_REPLY_CARD')
            _need(row['id'] not in previous, 'AGENT_REPLY_CARD')
            previous.add(row['id'])
            card = supplied[row['id']]
            alternatives=card.get('qualified_alternatives',{})
            _need(isinstance(alternatives,dict), 'AGENT_REPLY_CONTRACT')
            _choice(row['interpretation'], set(card['families']) | set(alternatives) | {'NULL', 'UNKNOWN'})
            supplied_rivals=card.get('rivals')
            rival_choices=set(card['families']) | {'NULL', 'UNKNOWN'}
            if isinstance(supplied_rivals,list):
                rival_choices.update(h['family'] for h in supplied_rivals if isinstance(h,dict)
                    and isinstance(h.get('family'),str))
            _choice(row['rival'],rival_choices)
            if isinstance(supplied_rivals,list):
                known_rivals={h.get('family') for h in supplied_rivals if isinstance(h,dict)
                    and isinstance(h.get('family'),str) and h.get('family') not in {
                        card.get('primary_family'),'NULL'}}
                material_rivals={h['family'] for h in supplied_rivals if isinstance(h,dict)
                    and h.get('family') in known_rivals
                    and bool((set(h.get('supporting_ids',()))|set(h.get('contradicting_ids',())))
                        & set(card.get('citations',{})))}
                if material_rivals:
                    _need(row['rival'] in material_rivals,'AGENT_REPLY_RIVAL')
                elif row['rival'] not in {'NULL','UNKNOWN'}:
                    _need(row['rival'] in known_rivals,'AGENT_REPLY_RIVAL')
            _choice(row['stage'], STAGES)
            _choice(row['decision'], {'HANDOFF', 'CONDITIONAL_RESEARCH',
                                      'WATCH', 'DECLINE', 'UNKNOWN'})
            _choice(row['next_question'], ALLOWED_QUESTIONS)
            _choice(row['deciding_factor'], {'ORDERED_CONFIRMATION', 'EARLY_SEQUENCE', 'RIVAL_STRONGER',
                'CONTRADICTION', 'SOURCE_GAP', 'EXPIRED_OR_NO_ROOM', 'FRICTION', 'SHARED_EXPOSURE',
                'NO_SUPPORTED_FORMATION'})
            _citations(row['support'], row['contradiction'], set(card['citations']))
            if summary_policy:
                _need(_analytical_text(row['summary'], set(card['citations'])),
                      'AGENT_REPLY_ADVICE')
                cited = set(row['support']) | set(row['contradiction'])
                _need(any(alias in row['summary'] for alias in cited), 'AGENT_REPLY_CITATION')
                _choice(row['rival_verdict'], RIVAL_VERDICTS)
                _need(row['rival_verdict'] != 'NO_MATERIAL_RIVAL'
                      or row['rival'] in {'NULL', 'UNKNOWN'}, 'AGENT_REPLY_RIVAL')
                _need(row['rival'] not in {'NULL', 'UNKNOWN'}
                      or row['rival_verdict'] in {'NO_MATERIAL_RIVAL', 'UNRESOLVED'},
                      'AGENT_REPLY_RIVAL')
            if row['decision'] in {'HANDOFF', 'CONDITIONAL_RESEARCH'}:
                target=card
                if row['interpretation'] != card['primary_family']:
                    target=supplied.get(alternatives.get(row['interpretation']))
                    need_qualified = row['decision'] == 'HANDOFF'
                    _need(isinstance(target,dict) and target['primary_family']==row['interpretation']
                        and (not need_qualified or target.get('qualification')=='QUALIFIED')
                        and target['native_symbol']==card['native_symbol']
                        and target['timeframe']==card['timeframe']
                        and target['reference']['id']==card['reference']['id'], 'AGENT_REPLY_ADVICE')
                    _need(any(c in row['support'] and c in card['citations'] and
                        card['citations'][c]==target['citations'].get(c) for c in target['formation_citations']),
                        'AGENT_REPLY_CITATION')
                if row['decision'] == 'CONDITIONAL_RESEARCH':
                    # Honest representation only: the deterministic conditional
                    # gate must already permit this card. No READY label is implied.
                    _need(target.get('conditional_research_eligible') is True
                          and row['stage'] not in {'READY_FOR_DEEP', 'FAST_WITH_ROOM'},
                          'AGENT_REPLY_ADVICE')
                    _need(bool(set(row['support']).intersection(target['formation_citations'])),
                          'AGENT_REPLY_CITATION')
                    selected += 1
                    continue
                _need(row['stage'] in {'READY_FOR_DEEP', 'FAST_WITH_ROOM'} and
                      (target['eligible'] or target.get('conditional_research_eligible')),
                      'AGENT_REPLY_ADVICE')
                # A card flagged eligible must meet every strict ready condition.
                # A conditionally eligible card may be handed off in the reply, but
                # the deterministic gate downgrades it to conditional research.
                if (request.get('handoff_policy') == 'STRICT_RESEARCH_READY_V1'
                        and target['eligible']):
                    _need(target.get('stage') in {'READY_FOR_DEEP', 'FAST_WITH_ROOM'}
                          and target.get('qualification') == 'QUALIFIED'
                          and target.get('room', {}).get('status') == 'ROOM_OBSERVED'
                          and target.get('economics', {}).get('status') == 'ECONOMICS_FAVORABLE_FOR_RESEARCH',
                          'AGENT_REPLY_ADVICE')
                _need(bool(set(row['support']).intersection(target['formation_citations'])),
                      'AGENT_REPLY_CITATION')
                selected += 1
        _need(selected <= 5, 'AGENT_REPLY_ADVICE')
        assessment = reply['assessment']
        _need(isinstance(assessment, dict) and set(assessment) == {'finding', 'citations'})
        _choice(assessment['finding'], {'RESEARCH_HANDOFFS'} if selected else {
            'NO_SUPPORTED_OPPORTUNITY', 'WATCH_ONLY', 'SOURCE_OR_COVERAGE_GAP'})
        overall = set(request['assessment_evidence'])
        overall.update(i for card in supplied.values() for i in card['citations'])
        _citations(assessment['citations'], [], overall)
    result = {'reply': reply, 'accepted': len(reply['rows'])}
    if request['stage'] == FINAL and request.get('partial_response_policy') == PARTIAL_SHORTLIST_POLICY:
        result['pending_ids'] = [card_id for card_id in supplied if card_id not in previous]
        result['partial_acceptance'] = bool(result['pending_ids'])
    return result


def _ordered_rows(rows, nominations, at):
    buckets = defaultdict(deque)
    for (name, tf), evidence in sorted(rows.items(), key=lambda item: fact_id(at, *item[0])):
        routes = nominations.get((name, tf), {}).get('routes', ())
        route = min(routes, key=lambda r: ('BCA'.index(r[0]), r)) if routes else 'OBSERVED_WITHOUT_NOMINATION'
        buckets[route, tf].append(evidence)
    # Respect the exact research routes, with a chance for independently
    # observed cases and both intervals before any bucket gets a second row.
    while buckets:
        for key in sorted(buckets):
            yield buckets[key].popleft()
            if not buckets[key]:
                del buckets[key]


def _attention_order(rows, nominations):
    """Round-robin independent lanes, with symmetric geometry within each lane."""
    buckets = defaultdict(deque)
    for key, row in rows.items():
        routes = tuple(nominations.get(key, {}).get('routes', ())) or ('OBSERVED_WITHOUT_NOMINATION',)
        for route in routes:
            buckets[route, key[1]].append(row)

    def order(row):
        facts = tuple(row['citations'].values())
        price = next((f['values'] for f in facts if f.get('scope') == 'BASIS_PRICE_PRECURSOR'), {})
        def read(key, default):
            value = price.get(key)
            return Decimal(str(value)) if value is not None else Decimal(default)
        clocks = [utc(f['known_by']).timestamp() for f in facts if f.get('known_by')]
        return (-bool(clocks), -max(clocks, default=0),
                min(abs(read('upper_distance', 'Infinity')), abs(read('lower_distance', 'Infinity'))),
                read('quiet_percentile', 'Infinity'),
                -abs(read('tr_fraction', '0')), -len(facts), row['id'])

    lanes = sorted(buckets)
    for lane in lanes:
        buckets[lane] = deque(sorted(buckets[lane], key=order))
    seen = set()
    while lanes:
        for lane in lanes:
            queue = buckets[lane]
            while queue and queue[0]['id'] in seen:
                queue.popleft()
            if queue:
                row = queue.popleft()
                seen.add(row['id'])
                yield row
        lanes = [lane for lane in lanes if buckets[lane]]


def _counts(rows):
    counts = Counter((route, row['timeframe']) for row in rows
        for route in row.get('routes', ()) or ('OBSERVED_WITHOUT_NOMINATION',))
    return {route + '/' + tf: count for (route, tf), count in sorted(counts.items())}


def _projection(f, *, full=False):
    row = {k: getattr(f, k) for k in ('measurement', 'value', 'units', 'timeframe', 'window_end',
        'known_at', 'available_at', 'received_at', 'response_hash', 'source_id', 'qualification',
        'fidelity', 'cluster', 'complete', 'verdict', 'reason')}
    limit = 2800 if f.measurement.startswith('AI_METHOD_') else 1500
    if not full and len(encode(f.value, compact=True)) > limit:
        row.update(value=None, value_sha256=digest(encode(f.value).encode()),
                   value_status='MODEL_INPUT_OMISSION')
    return row


def file_brief(request):
    guidance_bytes = ai_view.GUIDANCE.read_bytes()
    _need(digest(guidance_bytes) == request['guidance_sha256'], 'AGENT_SKILL_HASH')
    guidance = ai_view.stage_guidance(request['stage'], guidance_bytes)
    guidance = guidance.replace('Never read a skill file, look up tools, fetch sources, retry or\ndelegate. ', '')
    if request.get('input_budget_policy') == 'FILE_ANALYTICAL_INPUT_V2':
        guidance += ('\nChoose decision-changing questions: acceptance versus rejection, reclaim versus '
                     'continuation, reference validity, higher-timeframe conflict, remaining room, '
                     'relative strength or an essential source gap. Closed-history methods use the '
                     'registered method-sequence query. Any closed-history question may request '
                     'compatible executed participation, relative performance or derivatives context; '
                     'the initiating family is provenance, not an evidence restriction. M25/M26/M27/M29 '
                     'may use qualified current points; a current point does not establish a historical '
                     'sequence. An executed observation does not itself resolve the analytical question.')
    if (request.get('shortlist_layout') or
            request.get('stage') == DISCOVERY and request.get('input_budget_policy') == 'FILE_ANALYTICAL_INPUT_V2'):
        guidance += '\n' + ai_view.SHORTLIST_LEGEND
    if request.get('partial_response_policy') == PARTIAL_SHORTLIST_POLICY:
        guidance += ('\nA Shortlist may return a validated subset of rows when time is limited. '
                     'Include exactly one complete row for every card you finish reviewing; omit '
                     'unfinished cards and do not invent a decline or watch for them. The assessment '
                     'must describe only the submitted rows. Omitted cards remain pending and the '
                     'host will report the review as partial; do not claim full coverage or rank the '
                     'entire candidate set. This is the file-stage exception to the earlier one-row-'
                     'per-card instruction; every submitted row must still pass the full validator.')
    if request.get('investigation_reply_policy') in INVESTIGATION_POLICIES:
        if request['stage'] == DISCOVERY:
            guidance += ('\nFor F4/M05 with exactly one supporting frozen reference, you may use '
                         'TEST_SAME_REFERENCE_RECLAIM to ask whether a reclaim was observed before '
                         'qualified outside acceptance in the selected sequence. Use another objective '
                         'for any different question.')
            if request['investigation_reply_policy'] in {'M05_SEQUENCE_V2', *RICH_INVESTIGATION_POLICIES}:
                guidance += (' TEST_OPPOSING_RESPONSE_AFTER_RECLAIM asks whether later opposing initiative '
                             'occurred after that reclaim before accepted rebreak at the same reference.')
        else:
            field = ('reclaim_test' if request['investigation_reply_policy'] == 'M05_RECLAIM_V1'
                     else 'question-specific test')
            if request['investigation_reply_policy'] in RICH_INVESTIGATION_POLICIES:
                guidance += ('\nOptionally add investigation_answers. Each entry has question_id, outcome, '
                    'citation and, where required, explanation. Use the Q alias and the investigation\'s A '
                    'alias. For a typed test, SUPPORTED or CONTRADICTED must match its observed_outcome. For '
                    'another question, use those outcomes only with a complete qualified observation linked '
                    'to SAME_REFERENCE and a brief explanation without invented numbers. Use '
                    'PARTIALLY_ANSWERED with the linked A alias when only part of the question is settled. '
                    'Use UNRESOLVED_SOURCE, UNRESOLVED_FUTURE or NO_LONGER_MATERIAL with null citation and a '
                    'brief explanation when that is the honest outcome. Otherwise use UNRESOLVED and null '
                    'citation. This is a model interpretation, not deterministic certification. Missing '
                    'answers remain UNRESOLVED. Never change admission gates.')
            else:
                guidance += ('\nOptionally add investigation_answers to your reply. Each entry has question_id, '
                             'outcome and citation. Use the Q alias shown as question_id. Use '
                             f'SUPPORTED or CONTRADICTED only if {field}.observed_outcome matches, and '
                             'cite that investigation\'s A alias. Otherwise use UNRESOLVED and null citation. '
                             'Missing answers remain UNRESOLVED. This verdict covers the typed question only.')
    if request['stage'] == REVALIDATION:
        guidance += ('\nThis is a bounded final revalidation after a closed-bar cutoff rollover. '
                     'The original Shortlist and its decisions remain historical records. Re-decide only '
                     'the supplied refreshed candidates against the supplied current-cutoff evidence. '
                     'Do not infer that an unrefreshed candidate is current; do not create orders.')
    brief = guidance + '\n<analytical-view>\n' + encode(ai_view.analytical_view(request), compact=True) + '\n</analytical-view>'
    if len(brief.encode()) > request['max_input_bytes']:
        raise ContractError('AGENT_INPUT_SIZE')
    return brief


class AIResearch:
    def __init__(self, *, gateway=None, identity=None, limits=None, clock=None,
                 model_view=None, packet_directory=None, offline_frame_trial=False,
                 transport=None, absolute_started=None):
        self.gateway = gateway
        self.identity = identity
        self.limits = limits or Limits()
        self.clock = clock
        self.model_view = model_view
        self.packet_directory = packet_directory
        self.offline_frame_trial = offline_frame_trial
        self.transport = transport
        self.broad_limit = self.limits.file_max_broad_rows if transport == FILE_TRANSPORT else self.limits.max_broad_rows
        self.card_limit = self.limits.file_max_cards if transport == FILE_TRANSPORT else self.limits.max_cards
        self.question_limit = self.limits.file_max_questions if transport == FILE_TRANSPORT else self.limits.max_questions
        if transport not in (None, FILE_TRANSPORT) or (transport == FILE_TRANSPORT and
                (model_view != ai_view.VIEW or identity is not None or offline_frame_trial)):
            raise ContractError('AGENT_INPUT_SIZE')
        if offline_frame_trial and (identity is not None or model_view != ai_view.VIEW):
            raise ContractError('AGENT_INPUT_SIZE')
        # Scanning and evidence preparation happen before AI work and must not
        # consume the two-stage operational allowance.
        self.started = None
        self.absolute_started = absolute_started
        self.revalidation_started = None
        self.file_interactive_seconds = 0.0
        self.status = {'state': 'AI_DISCOVERY_NOT_STARTED', 'stages': {}, 'investigations': [],
            'limits': asdict(self.limits), 'current_market_interpretation': False,
            'trade_authorization': False, 'model_tasks': 0, 'provider_attempts': 0,
            'revalidation_attempts': 0, 'revalidation': None}

    def _request(self, stage, evidence, *, at, mode, extra, config):
        from .agent_review import _bounded_context
        from .engine_capabilities import manifest
        capabilities = {m['id']:m['status'] for m in manifest(config)['methods']}
        method_fields = ('necessary_evidence', 'temporal_sequence', 'false_positive_traps',
                         'competing_explanations', 'invalidation_conditions', 'fidelity')
        context = _bounded_context(extra.get('context', {}))
        active_methods = {m for row in evidence for m in row.get('methods', ())}
        active_methods.update(i['hypothesis']['method'] for i in extra.get('investigations', ()))
        registry = [{'id': m['id'], 'name': m['name'], 'status': capabilities[m['id']],
            'families': ['F' + family for family in METHOD_FAMILIES[m['id']]],
            **{k: m['implementation'][k] for k in method_fields}} for m in config['methods']
            if stage == DISCOVERY or m['id'] in active_methods]
        body = {'schema_version': REQUEST, 'agent_name': AGENT,
            'stage': stage, 'evidence_as_of_utc': at, 'mode': mode, 'evidence': evidence,
            'skill_sha256': digest((ROOT / '.agents/skills/market-research-review/SKILL.md').read_bytes()),
            'guidance_sha256': digest(GUIDANCE.read_bytes()), 'input_transport': COMPACT_PAGES,
            'max_input_bytes': self.limits.max_input_bytes,
            'model': self.identity['model'] if self.identity else None,
            'dispatch_reservation_policy': COMPACT_SUBMISSION_POLICY,
            'page_command_policy': STAGE_BOUND_PAGE_COMMANDS,
            'method_family_policy':'REGISTRY_FAMILY_ALLOWLIST_V1',
            'handoff_policy':'STRICT_RESEARCH_READY_V1',
            'review_batch_index': 1,
            'question_limit': self.question_limit, 'card_limit': self.card_limit,
            'horizon_hours': 15, 'closed_history_methods': sorted(CLOSED_METHODS), 'registry': registry,
            'families': [{k:f[k] for k in ('id','name')} for f in config['families']],
            'trade_authorization': False, **extra,
            'context': context}
        if self.model_view:
            _need(self.model_view == ai_view.VIEW, 'AGENT_INPUT_ALIAS_COLLISION')
            body['model_view'] = self.model_view
            body['guidance_sha256'] = digest(ai_view.GUIDANCE.read_bytes())
            body['reply_binding_policy'] = 'SERVER_BOUND_MATERIAL_V1'
            body['individual_interpretation_policy'] = INDIVIDUAL_INTERPRETATION_POLICY
            if (stage == DISCOVERY or
                    (stage in FINAL_STAGES and extra.get('investigations'))):
                body['investigation_reply_policy'] = 'AI_INTERPRETATION_V4'
            if stage in FINAL_STAGES and self.offline_frame_trial:
                _need(mode in {'AUTHENTIC_REPLAY', 'SYNTHETIC'}, 'AGENT_INPUT_SIZE')
                body.update(max_input_bytes=OFFLINE_TRIAL_BYTES, input_budget_policy=OFFLINE_TRIAL)
            if stage in FINAL_STAGES:
                from .native_identity import compact_adapter_supported
                shortlist_limit = self.limits.max_native_shortlist_input_bytes
                if shortlist_limit is not None and self.transport == FILE_TRANSPORT:
                    body.update(max_input_bytes=shortlist_limit, input_budget_policy=FILE_SHORTLIST_BUDGET)
                elif shortlist_limit is not None and compact_adapter_supported(self.identity):
                    body.update(max_input_bytes=shortlist_limit, input_budget_policy=NATIVE_SHORTLIST_BUDGET)
                body['shortlist_layout'] = ai_view.SHARED_SHORTLIST
                if 'candidate_ids' in body:
                    candidates = body.pop('candidate_ids')
                    body['candidate_manifest'] = {'count': len(candidates),
                        'sha256': digest(encode(candidates, compact=True).encode())}
                body['method_availability'] = [{'id': m['id'], 'name': m['name'], 'status': capabilities[m['id']]}
                    for m in config['methods'] if m['id'] not in active_methods]
        if self.identity:
            body['native_identity'] = self.identity
            body['reply_binding_policy'] = 'SERVER_BOUND_MATERIAL_V1'
        if self.transport == FILE_TRANSPORT:
            body['input_transport'] = FILE_TRANSPORT
            body['max_input_bytes'] = self.limits.file_max_input_bytes
            body['input_budget_policy'] = 'FILE_ANALYTICAL_INPUT_V2'
            if stage == FINAL:
                body['partial_response_policy'] = PARTIAL_SHORTLIST_POLICY
            body.pop('dispatch_reservation_policy', None)
            body.pop('page_command_policy', None)
            body['reply_binding_policy'] = 'SERVER_BOUND_MATERIAL_V1'
        body['as_of_utc'] = self.clock() if self.clock else at
        body['material_sha256'] = digest(encode(_material(body)).encode())
        return body

    def _start_clock(self):
        if self.started is None:
            self.started = monotonic()
        if self.absolute_started is None:
            self.absolute_started = self.started
        return self.started

    def _absolute_elapsed(self):
        self._start_clock()
        return max(0, monotonic() - self.absolute_started)

    def _absolute_remaining(self):
        return max(0, int(self.limits.absolute_runtime_seconds - self._absolute_elapsed()))

    def _start_revalidation_clock(self):
        if self.revalidation_started is None:
            self.revalidation_started = monotonic()
        return self.revalidation_started

    def _revalidation_elapsed(self):
        return max(0, monotonic() - self._start_revalidation_clock())

    def _revalidation_remaining(self):
        if self.transport == FILE_TRANSPORT:
            return self._absolute_remaining()
        return max(0, int(self.limits.file_stage_seconds - self._revalidation_elapsed()))

    def _elapsed(self):
        elapsed = monotonic() - self._start_clock()
        if self.transport == FILE_TRANSPORT:
            elapsed -= self.file_interactive_seconds
        return max(0, elapsed)

    def _request_wait(self, remaining):
        # File reasoning shares the invocation-to-delivery allowance.
        if self.transport == FILE_TRANSPORT:
            return self._absolute_remaining()
        return max(1, min(self.limits.freshness_seconds, remaining))

    def _processing_remaining(self):
        if self.transport == FILE_TRANSPORT:
            return self._absolute_remaining()
        return max(0, int(self.limits.deadline_seconds - self._elapsed()))

    def _run(self, stage, evidence, *, at, mode, extra, config):
        self._start_clock()
        if self.model_view and stage in self.status['stages']:
            prior = self.status['stages'][stage]
            if (stage == REVALIDATION and prior.get('status') in
                    {'AI_REVALIDATION_FILE_VALIDATED', 'AI_REVALIDATION_VERIFIED'}):
                return prior.get('reply', {}).get('rows')
            return None
        revalidation = stage == REVALIDATION
        if revalidation:
            self._start_revalidation_clock()
        pending = {'DISCOVERY': 'AI_DISCOVERY_PENDING', FINAL: 'AI_SHORTLIST_PENDING',
                   REVALIDATION: 'AI_REVALIDATION_PENDING'}[stage]
        detail = {'status': pending}
        if revalidation:
            detail['revalidation'] = True
        if stage in FINAL_STAGES and self.model_view and 'candidate_ids' in extra:
            # The existing stage audit retains the full ordered ledger. The request
            # binds it by count and hash without copying it into each candidate packet.
            detail['candidate_ids'] = list(extra['candidate_ids'])
        self.status['state'] = pending
        self.status['stages'][stage] = detail
        detail.update(processing_elapsed_seconds=round(self._elapsed(), 3),
            absolute_elapsed_seconds=round(self._absolute_elapsed(), 3),
            absolute_runtime_remaining_seconds=self._absolute_remaining())
        if self.gateway is None:
            detail.update(status='AI_PROVIDER_UNAVAILABLE', reason='NO_NATIVE_GATEWAY')
        elif self._absolute_remaining() <= 0:
            detail.update(status='AI_WORKFLOW_ABSOLUTE_RUNTIME_LIMIT',
                          reason='ABSOLUTE_RUNTIME_LIMIT_REACHED')
        elif revalidation and (self.status.get('revalidation_attempts', 0) >= 1
                or self._revalidation_remaining() <= 0):
            detail.update(status='AI_REVALIDATION_INCOMPLETE', reason='REVALIDATION_STAGE_DEADLINE_EXHAUSTED')
        elif not revalidation and (self.status['model_tasks'] >= self.limits.max_native_tasks
                or self.status['provider_attempts'] >= self.limits.max_provider_attempts
                or self._processing_remaining() <= 0):
            detail.update(status='AI_PROVIDER_UNAVAILABLE', reason='NATIVE_TASK_OR_TIME_BUDGET_EXHAUSTED')
        else:
            try:
                chosen = list(evidence)
                binding = None
                while True:
                    selection = {**extra,
                        'omitted_count': extra.get('omitted_count', 0) + len(evidence) - len(chosen)}
                    if self.model_view and stage == DISCOVERY:
                        counts = _counts(chosen)
                        selection['view_coverage'] = {**extra.get('view_coverage', {}), 'selected_by_lane': counts}
                    request = self._request(stage, chosen, at=at, mode=mode, extra=selection, config=config)
                    try:
                        if self.transport == FILE_TRANSPORT:
                            brief = file_brief(request)
                        else:
                            from .native_codex import review_brief
                            brief = review_brief(request)
                        if self.model_view and self.packet_directory is not None and self.transport != FILE_TRANSPORT:
                            from .native_handoff import packet
                            from .agent_review import request_file_text
                            request_file_text(request)
                            _, _, pages = packet(request, self.packet_directory)
                            detail['frame_bytes'] = [len(page.encode()) for page in pages]
                        break
                    except ContractError as error:
                        if str(error) != 'AGENT_INPUT_SIZE' or not chosen:
                            raise
                        binding = 'PACKET_OR_NATIVE_FRAME_BYTE_LIMIT'
                        last = chosen.pop()
                        if self.model_view and stage in FINAL_STAGES:
                            key = _dossier_key(last)
                            chosen = [row for row in chosen if _dossier_key(row) != key]
                            kept = {row['id'] for row in chosen}
                            chosen = [{**row, 'qualified_alternatives': {
                                family: cid for family, cid in row.get('qualified_alternatives', {}).items()
                                if cid in kept}} for row in chosen]
                if evidence and not chosen:
                    raise ContractError('AGENT_INPUT_SIZE')
                detail.update(material_sha256=request['material_sha256'],
                    supplied_ids=[e['id'] for e in chosen], omitted_count=request['omitted_count'],
                    request_evidence_as_of_utc=at, request_created_at_utc=request['as_of_utc'],
                    packet_bytes=len(brief.encode()), input_sha256=digest(brief.encode()))
                if self.model_view:
                    detail['model_view'] = self.model_view
                    if binding:
                        detail['coverage_limitation'] = binding
                    if stage == DISCOVERY:
                        detail['coverage'] = request['view_coverage']
                        if len(chosen) < self.broad_limit:
                            detail.setdefault('coverage_limitation', 'INSUFFICIENT_CITABLE_ROWS')
                    else:
                        detail['dossier_count'] = len({_dossier_key(row) for row in chosen})
                        detail['omitted_ids'] = sorted(set(extra.get('candidate_ids', ())) -
                                                       set(detail['supplied_ids']))
                if stage in FINAL_STAGES:
                    detail['handoff_policy'] = request.get('handoff_policy')
                    detail['primary_families']={e['id']:e['primary_family'] for e in request['evidence']}
                    detail['qualified_alternatives']={e['id']:e.get('qualified_alternatives',{})
                        for e in request['evidence'] if e.get('qualified_alternatives')}
                if revalidation:
                    self.status['revalidation_attempts'] = self.status.get('revalidation_attempts', 0) + 1
                    remaining = self._revalidation_remaining()
                else:
                    self.status['model_tasks'] += 1
                    remaining = self._processing_remaining()
                detail['stage_budget_seconds'] = remaining
                if remaining <= 0:
                    raise ContractError('REVALIDATION_STAGE_DEADLINE_EXHAUSTED' if revalidation
                                        else 'NATIVE_TASK_OR_TIME_BUDGET_EXHAUSTED')
                per_request_wait = min(self._request_wait(remaining), self._absolute_remaining())
                if revalidation:
                    per_request_wait = min(per_request_wait, remaining)
                detail['reasoning_allowance_seconds'] = per_request_wait
                if per_request_wait <= 0:
                    raise ContractError('ABSOLUTE_RUNTIME_LIMIT_REACHED')
                if self.transport == FILE_TRANSPORT and not revalidation:
                    wait_started = monotonic()
                    try:
                        collected = self.gateway(request, per_request_wait)
                    finally:
                        self.file_interactive_seconds += max(0, monotonic() - wait_started)
                        self.status['file_interactive_seconds'] = self.file_interactive_seconds
                else:
                    collected = self.gateway(request, per_request_wait)
                collector = collected.get('collector', {})
                if self.transport == FILE_TRANSPORT:
                    raw = collected['raw']
                    detail['file_transport'] = collected['file_transport']
                    detail['provenance'] = 'FILE_SUBMISSION; MODEL_AUTHORSHIP_NOT_INDEPENDENTLY_VERIFIED'
                else:
                    detail['native_collector'] = collector
                receipt = collected.get('receipt')
                self.status['provider_attempts'] += collector.get('observed_model_attempts', 0)
                if self.transport != FILE_TRANSPORT and receipt is None:
                    reason = (collector.get('terminal_error') or {}).get('code', collector['status'])
                    detail.update(status=('AI_REVALIDATION_INCOMPLETE' if revalidation
                        else _failed_state(reason)), reason=reason)
                else:
                    if self.transport != FILE_TRANSPORT:
                        raw = collected['raw']
                        _need(receipt.get('native_invocation_verified') is True and
                        receipt.get('skill_and_request_read_completely') is True and
                        receipt.get('unauthorized_tool_operations') == 0 and
                        receipt.get('native_identity') == self.identity and
                        (self.identity is None or receipt.get('packet_sha256') == detail['input_sha256']) and
                        (self.identity is None or receipt.get('native_turn_ref') not in {
                            s.get('receipt', {}).get('native_turn_ref') for s in self.status['stages'].values()}) and
                        receipt.get('material_sha256') == request['material_sha256'] and
                        receipt.get('reply_sha256') == digest(raw.encode()) and
                        type(receipt.get('model_requests')) is int and receipt['model_requests'] > 0 and
                        receipt['model_requests'] == collector.get('observed_model_attempts'),
                            'NATIVE_AGENT_RECEIPT_REQUIRED')
                        detail['receipt'] = receipt
                    if self.status['provider_attempts'] > self.limits.max_provider_attempts:
                        raise ContractError('NATIVE_PROVIDER_ATTEMPT_BUDGET')
                    detail.update(raw_reply=raw, raw_reply_sha256=digest(raw.encode()))
                    checked = validate(parse_reply(raw), request)
                    if stage==DISCOVERY:
                        accepted_rows=checked['accepted_rows'];rejected_rows=checked['rejected_rows']
                        verified=(('AI_DISCOVERY_FILE_PARTIALLY_ACCEPTED' if rejected_rows else 'AI_DISCOVERY_FILE_VALIDATED')
                            if self.transport == FILE_TRANSPORT else
                            ('AI_DISCOVERY_PARTIALLY_ACCEPTED' if rejected_rows else 'AI_DISCOVERY_VERIFIED'))
                        detail.update(status=verified,reply=checked['reply'],raw_reply=raw,
                            raw_reply_sha256=digest(raw.encode()),accepted=len(accepted_rows),
                            accepted_rows=accepted_rows,rejected_rows=rejected_rows,
                            partial_acceptance=bool(rejected_rows))
                        if rejected_rows and not accepted_rows:
                            detail.update(status='AI_ANALYTICAL_VALIDATION_FAILED',
                                reason='NO_VALID_DISCOVERY_HYPOTHESES')
                            self.status['state']='AI_ANALYTICAL_VALIDATION_FAILED'
                            return None
                        self.status['state']=verified
                        return accepted_rows
                    verified = ('AI_SHORTLIST_FILE_VALIDATED' if self.transport == FILE_TRANSPORT
                                else 'AI_SHORTLIST_VERIFIED')
                    if revalidation:
                        verified = ('AI_REVALIDATION_FILE_VALIDATED' if self.transport == FILE_TRANSPORT
                                    else 'AI_REVALIDATION_VERIFIED')
                    pending_ids = (sorted(set(checked.get('pending_ids', ()))
                        | set(detail.get('omitted_ids', ())))
                        if stage == FINAL and self.transport == FILE_TRANSPORT else [])
                    if pending_ids:
                        verified = 'AI_SHORTLIST_FILE_PARTIALLY_ACCEPTED'
                        detail.update(partial_acceptance=True, pending_ids=pending_ids,
                            accepted_ids=[row['id'] for row in checked['reply']['rows']],
                            reason='SHORTLIST_REVIEW_INCOMPLETE')
                    detail.update(status=verified,reply=checked['reply'],accepted=checked['accepted'])
                    if checked.get('contradiction_attributions'):
                        detail['contradiction_attributions'] = checked['contradiction_attributions']
                    if 'investigation_answers' in checked:
                        detail['investigation_answers'] = checked['investigation_answers']
                        answers = {row['question_id']: row for row in checked['investigation_answers']}
                        self.status['investigations'] = [
                            {**item, 'analytical_resolution': answers[item['question_id']]['outcome'],
                             **({'analytical_interpretation': answers[item['question_id']]}
                                if answers[item['question_id']].get('interpretation_kind') else {})}
                            if item['question_id'] in answers else item
                            for item in self.status['investigations']]
                    detail['completed_at_utc'] = self.clock() if self.clock else at
                    self.status['state']=verified
                    if revalidation:
                        detail['revalidated'] = len(checked['reply']['rows'])
                        detail['revalidation_completed_at_utc'] = detail['completed_at_utc']
                    return checked['reply']['rows']
            except ContractError as error:
                absolute_timeout = (str(error) == 'ABSOLUTE_RUNTIME_LIMIT_REACHED'
                    or self._absolute_remaining() <= 0)
                detail.update(status=('AI_WORKFLOW_ABSOLUTE_RUNTIME_LIMIT' if absolute_timeout else
                    'AI_REVALIDATION_INCOMPLETE' if revalidation else _failed_state(str(error))),
                    reason='ABSOLUTE_RUNTIME_LIMIT_REACHED' if absolute_timeout else str(error))
        self.status['state'] = detail['status']
        return None

    def discover(self, rows_by_tf, nominations, *, at, cutoffs, mode, facts, references, context, config, eligible_count=None, price_packs=None):
        from .observations import WIDTHS
        if self.gateway is None:
            return self._run(DISCOVERY, [], at=at, mode=mode, extra={}, config=config)
        rows = {}
        source_records = defaultdict(dict)
        for f in facts.values():
            if f.timeframe in cutoffs and f.usable(as_of=at, cutoff=cutoffs[f.timeframe]):
                if f.cluster != 'PRICE_PATH':
                    source_records[f.instrument.native_symbol, f.timeframe][f.id] = _projection(f, full=bool(self.model_view))
        for tf, broad in rows_by_tf.items():
            for symbol, row in broad.items():
                if utc(row['received_at']) <= utc(at) and 0 <= (utc(at) - utc(cutoffs[tf])).total_seconds() < max(7200,WIDTHS[tf]):
                    values = {k:v for k,v in row['values'].items() if k != 'quote_rvol32'}
                    providers={f.get('provider') for f in row.get('fields',{}).values()}
                    scope=('BASIS_AND_LOCAL_PRICE_PRECURSORS' if {'basis','binance'}<=providers else
                           'LOCAL_CLOSED_CANDLE_PRICE_PRECURSOR' if 'binance' in providers else 'BASIS_PRICE_PRECURSOR')
                    source_records[symbol, tf][row['evidence_ids'][0]] = {'values': values,
                        'source_hashes': row['source_hashes'], 'received_at': row['received_at'],
                        'cutoff': cutoffs[tf], 'scope':scope,
                        **((price_packs or {}).get(tf, {}) if self.model_view else {})}
        for key, nomination in nominations.items():
            for r in nomination.get('remote_causal_evidence', ())[:2]:
                if utc(r['known_by']) <= utc(at):
                    source_records[key][r['evidence_id']] = {**r, 'scope': 'REGISTERED_REMOTE_MASK_PRECURSOR'}
            specialist = nomination.get('specialist_source')
            if specialist:
                envelope = specialist['source_envelope']
                if utc(envelope['received_at']) <= utc(at):
                    source_records[key][specialist['evidence_ids'][0]] = {
                        'method': specialist['specialist_method'], 'source_envelope': envelope,
                        'scope': 'QUALIFIED_SPECIALIST_NOMINATION'}
        for ref in references:
            key = ref.native_symbol, ref.timeframe
            if key in source_records and utc(ref.available_at) <= utc(at) <= utc(ref.valid_until):
                if len(source_records[key]) < 4:
                    source_records[key][ref.id] = {'reference': asdict(ref), 'scope': 'FROZEN_REFERENCE'}
        for (symbol, tf), citations in source_records.items():
            nomination = nominations.get((symbol, tf), {})
            rows[symbol, tf] = {'id': fact_id(symbol, tf, cutoffs[tf]), 'native_symbol': symbol,
                'timeframe': tf, 'cutoff': cutoffs[tf], 'citations': citations,
                'routes': nomination.get('routes', ()), 'prior_families': nomination.get('families', ())}
        ordered = list(_attention_order(rows, nominations) if self.model_view
                       else _ordered_rows(rows, nominations, cutoffs))
        self.status['broad_coverage']={'observed_symbol_timeframes':len(rows),
            'nominated_symbol_timeframes':len(nominations),
            'nominations_without_citable_row':len(set(nominations)-set(rows))}
        self.discovery_rows = {r['id']: r for r in ordered}
        if self.model_view:
            self.status['broad_coverage'].update(
                candidates_by_lane=_counts(ordered),
                observed_by_timeframe=dict(Counter(tf for _, tf in rows)),
                price_by_timeframe={tf: len(rows) for tf,rows in rows_by_tf.items()},
                eligible_contracts=eligible_count,
                nominations_without_citable_scope=sorted(set(nominations) - set(rows)))

        if not rows:
            self.status['state'] = 'AI_INPUT_INVALID'
            self.status['stages'][DISCOVERY] = {'status': 'AI_INPUT_INVALID', 'reason': 'NO_SOURCE_CITED_BROAD_EVIDENCE'}
            return None
        extra = {}
        if self.model_view:
            extra['view_coverage'] = {k: v for k, v in self.status['broad_coverage'].items()
                                      if k != 'nominations_without_citable_scope'}
        result = self._run(DISCOVERY, ordered[:self.broad_limit], at=at, mode=mode,
            extra={'context': context, 'omitted_count': max(0, len(rows) - self.broad_limit),
                   'cutoffs': cutoffs, 'closed_history_question_budget': self.question_limit, **extra}, config=config)
        if self.model_view:
            stage = self.status['stages'][DISCOVERY]
            stage['omitted_ids'] = sorted(set(self.discovery_rows) - set(stage.get('supplied_ids', ())))
        return result

    def shortlist(self, cards, reviews, facts, *, at, mode, context, config, conditional, shadow_selected=()):
        candidate_ids = [card.id for card in cards]
        evidence = self._shortlist_evidence(cards, reviews, facts, at=at, mode=mode,
            conditional=conditional, candidate_ids=candidate_ids, shadow_selected=shadow_selected)
        return self._run(FINAL, evidence, at=at, mode=mode, extra={
            'context': context, 'assessment_evidence': self._assessment_evidence(),
            'omitted_count': len(cards) - len(evidence),
            'discovery_material_sha256': self.status['stages'][DISCOVERY]['material_sha256'],
            'investigations': self.status['investigations'],
            'live_specialist_acquisition': live_specialist_acquisition(self.status),
            **({'candidate_ids': candidate_ids, 'investigation_scope': self.status.get('investigation_scope')}
               if self.model_view else {})}, config=config)

    def revalidate(self, cards, reviews, facts, *, at, mode, context, config, conditional,
                   candidate_ids=None, shadow_selected=()):
        """Ask the same configured provider to re-decide refreshed candidates only."""
        candidate_ids = list(candidate_ids or [card.id for card in cards])
        evidence = self._shortlist_evidence(cards, reviews, facts, at=at, mode=mode,
            conditional=conditional, candidate_ids=candidate_ids, shadow_selected=shadow_selected)
        return self._run(REVALIDATION, evidence, at=at, mode=mode, extra={
            'context': context, 'assessment_evidence': self._assessment_evidence(),
            'omitted_count': 0,
            'discovery_material_sha256': self.status['stages'][DISCOVERY]['material_sha256'],
            'investigations': self.status['investigations'],
            **({'candidate_ids': candidate_ids, 'investigation_scope': self.status.get('investigation_scope')}
               if self.model_view else {})}, config=config)

    def _assessment_evidence(self):
        evidence = shortlist_assessment_evidence(self.discovery_rows,
            self.status['stages'][DISCOVERY]['supplied_ids'], self.status['investigations'])
        # A context observation placed on a card is cited through that card's
        # E alias. Keeping the same fact in the global A scope would collide.
        moved = getattr(self, '_context_in_cards', set())
        return {key: value for key, value in evidence.items() if key not in moved}

    def _shortlist_evidence(self, cards, reviews, facts, *, at, mode, conditional,
                            candidate_ids, shadow_selected=()):
        by_review = {r['card_id']: r for r in reviews}
        admissible = {row['card_id'] for row in conditional}
        self._context_in_cards = set()
        context_by_scope = defaultdict(list)
        for investigation in self.status.get('investigations', ()):
            context_id = investigation.get('context_evidence_id')
            if context_id in facts:
                context_by_scope[(investigation.get('native_symbol'),
                                  investigation.get('timeframe'))].append(investigation)
        evidence = []
        per_symbol = defaultdict(deque)
        selected_by_scope = {(entry['native_symbol'], entry['timeframe']): entry
                             for entry in shadow_selected}
        for card in cards:
            review = by_review[card.id]
            primary = next(h for h in card.hypotheses if h.family == card.primary_family)
            required = set(primary.supporting_ids + primary.contradicting_ids)
            event_ids = {e['id'] for e in card.events[-6:]}
            event_ids.update(e['id'] for e in [e for e in card.events if e['id'] in required][-6:])
            events = {e['id']: {k:e[k] for k in ('kind', 'known_at', 'available_at')}
                      | {'source_ids_sha256':digest(encode(e['source_ids']).encode())}
                      for e in card.events if e['id'] in event_ids}
            catalog = {i: facts[i] for i in card.evidence_ids if i in facts and utc(facts[i].received_at) <= utc(at)}
            # Keep full causal and numeric evidence in the ledger. The packet
            # names its projections and only transmitted IDs can be cited.
            useful = {'RESEARCH_PRICE','SPREAD_BPS','DEPTH_USDT_WITHIN_ROOM','ROUND_TRIP_FEE_BPS',
                'FUNDING_BOUND_BPS','SLIPPAGE_BOUND_BPS','REFERENCE_SIGNIFICANCE','CAUSAL_SEQUENCE','HORIZON_RELEVANT'}
            salient = sorted(catalog, key=lambda i: (catalog[i].measurement not in useful,
                                                      catalog[i].measurement, i))[:8]
            method_omissions = []
            if self.model_view:
                required_events = {i for h in card.hypotheses for i in
                                   (*h.supporting_ids, *h.contradicting_ids)}
                # A final observation of any transition kind can falsify a rival.
                latest = {e['kind']: e['id'] for e in card.events}
                keep = required_events | set(latest.values())
                events = {e['id']: {k: v for k, v in e.items() if k != 'id'}
                          for e in card.events if e['id'] in keep and utc(e['available_at']) <= utc(at)}
                salient = sorted(i for i, item in catalog.items()
                                  if item.measurement in useful or i in required_events)
                values = {**{i: _projection(catalog[i], full=True) for i in salient}, **events}
                selected = selected_by_scope.get((card.native_symbol, card.timeframe), {})
                analytical, method_omissions = _card_measurements(card, selected, at)
                values.update(analytical)
            else:
                values = {**{i: _projection(catalog[i]) for i in salient}, **events}
            investigation_context = []
            for investigation in context_by_scope.get((card.native_symbol, card.timeframe), ()):
                if card.reference.id not in _investigation_reference_ids(investigation):
                    continue
                context_id = investigation['context_evidence_id']
                if context_id not in values:
                    values[context_id] = _projection(facts[context_id], full=bool(self.model_view))
                observation = investigation.get('context_observation') or {}
                investigation_context.append({
                    'id': context_id,
                    'method': investigation.get('hypothesis', {}).get('method'),
                    'family': investigation.get('hypothesis', {}).get('family'),
                    'objective': investigation.get('hypothesis', {}).get('objective'),
                    'scope': ('CONTEXT_OBSERVATION_QUALIFIED'
                              if observation.get('complete') is True
                              and observation.get('qualification') == 'QUALIFIED'
                              else 'CONTEXT_OBSERVATION_PARTIAL_OR_UNQUALIFIED'),
                })
            # Retained/synthetic comparisons may inspect the same source-bar
            # roots as the shadow methods. Live admission remains unaffected.
            shadow_rows=[]
            if mode in {'SYNTHETIC','AUTHENTIC_REPLAY'}:
                for selected in shadow_selected:
                    if (selected.get('native_symbol')!=card.native_symbol or
                            selected.get('timeframe')!=card.timeframe):
                        continue
                    for method in selected.get('analytical_engine',{}).get('shadow_methods',()):
                        shadow_rows.append({k:method[k] for k in ('id','variant_id','state','mode','rank_eligible')})
                        for observation in method.get('events',())[-2:]:
                            if utc(observation['available_at'])<=utc(at):
                                values.setdefault(observation['event_root_id'],{
                                    'method':method['id'],'variant':method['variant_id'],
                                    'scope':'SHADOW_ONLY_UNQUALIFIED','observation':observation})
            if not values:
                continue
            formation_ids = sorted(required.intersection(events))
            if not formation_ids:
                formation_ids = [i for i in salient if catalog[i].qualification == 'QUALIFIED'
                                 and catalog[i].measurement == 'CAUSAL_SEQUENCE']
            room = review.get('research_room', review['room'])
            ref = asdict(card.reference)
            if mode == 'AUTHENTIC_REPLAY':
                dependencies = ref.pop('dependency_ids', ())
                if dependencies:
                    ref['dependency_count'] = len(dependencies)
                    ref['dependency_sha256'] = digest(encode(dependencies).encode())
            if not self.model_view:
                ref.pop('source_ids')
            rivals = [{'family': h.family, 'direction': h.direction, 'verdict': h.verdict,
                'supporting_ids': [i for i in h.supporting_ids if i in values],
                'contradicting_ids': [i for i in h.contradicting_ids if i in values]} for h in card.hypotheses]
            per_symbol[card.native_symbol].append({'id': card.id, 'native_symbol': card.native_symbol,
                'timeframe': card.timeframe, 'reference': {'id':card.reference.id,**ref},
                'side': primary.direction,
                'families': card.family_ids, 'primary_family': card.primary_family, 'methods': card.method_ids,
                'stage': review['stage'],
                'eligible': review['stage'] in {'READY_FOR_DEEP', 'FAST_WITH_ROOM'} and card.qualification == 'QUALIFIED',
                'conditional_research_eligible': card.id in admissible,
                'citations': values, 'formation_citations': formation_ids,
                'event_order': list(events), 'omitted_facts': len(catalog) - len(salient),
                **({'omitted_fact_measurements': sorted(set(f.measurement for i, f in catalog.items() if i not in salient)),
                    'omitted_event_kinds': sorted(set(e['kind'] for e in card.events if e['id'] not in events)),
                    'omitted_method_values': method_omissions, 'cutoff': card.cutoff,
                    'reference_lifecycle': review.get('reference_lifecycle', 'OBSERVED_FORMATION_STAGE:' + review['stage']),
                    'horizon_status': review.get('horizon', review.get('horizon_status'))} if self.model_view else {}),
                'omitted_events': len(card.events) - len(events), 'qualification': card.qualification,
                'rivals': rivals, 'missing': review['missing_necessary_inputs'],
                **({'investigation_context': investigation_context} if investigation_context else {}),
                **({'shadow_methods':shadow_rows} if shadow_rows else {}),
                'room': {k:v for k,v in room.items() if k not in {'evidence_ids','missing_source_ids'}},
                'economics': {k:v for k,v in review['economics'].items() if k not in {'evidence_ids','assumption_evidence_ids'}},
                'exposure_cluster': review['exposure_cluster']})
        for group in per_symbol.values():
            ordered = sorted(group, key=lambda row: not row['eligible'])
            group.clear()
            group.extend(ordered)
        investigated = {r['native_symbol'] for r in self.status['investigations']}
        while per_symbol:
            for key in sorted(per_symbol, key=lambda n: (not per_symbol[n][0]['eligible'], n not in investigated, n)):
                evidence.append(per_symbol[key].popleft())
                if not per_symbol[key]:
                    del per_symbol[key]
        candidate_ids = [card.id for card in cards]
        if self.model_view:
            groups = {}
            for row in evidence:
                groups.setdefault(_dossier_key(row), []).append(row)
            evidence = []
            if self.transport == FILE_TRANSPORT:
                # Give distinct references a first card before adding rivals.
                queues = [deque(group) for group in groups.values()]
                while queues and len(evidence) < self.card_limit:
                    remaining = []
                    for group in queues:
                        if len(evidence) >= self.card_limit:
                            break
                        evidence.append(group.popleft())
                        if group:
                            remaining.append(group)
                    queues = remaining
            else:
                for group in groups.values():
                    if len(evidence) + len(group) <= self.card_limit:
                        evidence.extend(group)
        else:
            evidence=evidence[:self.card_limit]
        self._context_in_cards = {item['id'] for row in evidence
                                  for item in row.get('investigation_context', ())}
        # A rival can replace a provisional family only if a separate card for
        # the same reference already passed its own qualification and review.
        for current in evidence:
            alternatives={}
            for other in evidence:
                family=other['primary_family']
                if (other['id']==current['id'] or family==current['primary_family'] or family in alternatives
                        or not other['eligible'] or other['qualification']!='QUALIFIED'
                        or not other['formation_citations'] or other['native_symbol']!=current['native_symbol']
                        or other['timeframe']!=current['timeframe']
                        or other['reference']['id']!=current['reference']['id']):
                    continue
                if any(citation in current['citations'] and
                        current['citations'][citation]!=other['citations'].get(citation)
                        for citation in other['formation_citations']):
                    continue
                alternatives[family]=other['id']
                for citation in other['formation_citations']:
                    if citation in other['citations']:
                        current['citations'].setdefault(citation,other['citations'][citation])
            if alternatives:current['qualified_alternatives']=alternatives
        return evidence


def _card_measurements(card, selected, at):
    values, omitted = {}, []
    if not selected or utc(selected['source']['receipt']['received_at_utc']) > utc(at):
        return values, ['SELECTED_ANALYTICAL_BUNDLE_UNAVAILABLE_AT_CUTOFF']
    source = selected['source']
    provenance = {'source_hashes': [source['source_response_sha256']],
                  'received_at': source['receipt']['received_at_utc'], 'cutoff': source['cutoff'],
                  'fidelity': 'SELECTED_OFFICIAL_CLOSED_BAR_RECONSTRUCTION',
                  'qualification': 'METHOD_CALCULATION_ONLY; NO_ADMISSION_PROMOTION'}
    engine = selected['analytical_engine']
    for family in engine['families']:
        if family.get('reference_id') == card.reference.id and family['details']:
            key = family['id']
            values[key] = {**provenance, 'formula_version': family['formula_version'],
                'scope': 'SAME_ORIGINAL_REFERENCE_FAMILY_RESULT', 'family': family['family'],
                'known_at': family['known_at'], 'available_at': family['available_at'],
                'status': family['status'], 'verdict': family['verdict'], 'observations': family['details']}
    for method in engine['methods']:
        method_id = method['method_id']
        if method_id not in set(card.method_ids) | {'M19', 'M20', 'M21', 'M29'} or method['status'] != 'COMPUTED':
            continue
        value = method['value']
        if method_id == 'M20' and isinstance(value, dict) and 'value' in value:
            value = {key: value[key] for key in ('measured_balance', 'value')}
            omitted.append(method_id + ':REVERSION_FORMATION')
        if method_id not in {'M19', 'M20', 'M21', 'M29'} or len(encode(value, compact=True)) > 1400:
            omitted.append(method_id + ':FULL_METHOD_VALUE')
            continue
        key = fact_id(card.native_symbol, card.timeframe, source['cutoff'], method_id, source['source_response_sha256'])
        values[key] = {**provenance, 'formula_version': method['version'],
            'scope': 'CONTRACT_TIMEFRAME_METHOD_OBSERVATION; NOT_SAME_REFERENCE_CONFIRMATION',
            'method': method_id, 'observations': value}
    return values, omitted


def _dossier_key(row):
    return row['native_symbol'], row['timeframe'], row['reference']['id']


def _failed_state(reason):
    if reason.startswith('FILE_'):
        return 'AI_FILE_EXCHANGE_INCOMPLETE'
    if any(key in reason for key in ('STALE', 'FUTURE', 'CLOCK_INVALID', 'AFTER_SNAPSHOT')):
        return 'AI_EVIDENCE_STALE'
    if any(key in reason for key in ('QUOTA', 'RATE_LIMIT', 'PROVIDER_UNSUPPORTED', 'TASK_FAILED', 'ATTEMPT_BUDGET')):
        return 'AI_PROVIDER_UNAVAILABLE'
    if reason.startswith('AGENT_') or reason == 'NATIVE_REVIEW_REQUEST_HASH':
        return 'AI_INPUT_INVALID'
    return 'AI_RECEIPT_UNVERIFIED'


def research_with_files(directory, *, clock, progress=None, provider_model=None, absolute_started=None,
                        absolute_runtime_seconds=None):
    """Use the existing worker and scanner with a bounded local exchange."""
    from .file_transport import publish, wait
    from .settings import load_config

    def gateway(request, remaining):
        evidence = file_brief(request)
        ready = publish(directory, request, evidence, remaining)
        if progress:
            progress('FILE_REVIEW_READY', ai_stage=request['stage'])
        wait_started = monotonic()
        raw = wait(directory, request['stage'], remaining, request=request, evidence=evidence)
        wait_seconds = max(0, monotonic() - wait_started)
        if progress:
            progress('FILE_REVIEW_ACCEPTED', ai_stage=request['stage'])
        return {'raw': raw, 'file_transport': {'stage': request['stage'],
            'material_sha256': ready['material_sha256'], 'evidence_sha256': ready['evidence_sha256'],
            'reply_sha256': digest(raw.encode()), 'provenance': ready['provenance'],
            'interactive_wait_seconds': wait_seconds}}

    limits_config=dict(load_config().get('ai_core', {}))
    if absolute_runtime_seconds is not None:
        limits_config['absolute_runtime_seconds']=absolute_runtime_seconds
    research = AIResearch(gateway=gateway, clock=clock, limits=Limits(**limits_config),
                          model_view=ai_view.VIEW, transport=FILE_TRANSPORT,
                          absolute_started=absolute_started)
    research.status.update(transport=FILE_TRANSPORT, model_execution_observed=False,
                           provenance='FILE_SUBMISSION; MODEL_AUTHORSHIP_NOT_INDEPENDENTLY_VERIFIED')
    if provider_model is not None:
        research.status['provider_model'] = provider_model
    return research


def research_with_native(directory, *, audit_config, identity, clock, progress=None, wait_seconds=600, model_view=None):
    """Build a gateway to the existing one-shot native dispatcher and verifier."""
    import os
    import sqlite3
    from .agent_review import request_file_text
    from .native_app import failure, wait_for_reply
    from .native_identity import compact_adapter_supported, local_path, under_work

    def gateway(request, remaining):
        result = {}
        material = request['material_sha256']
        try:
            if not compact_adapter_supported(identity):
                raise ContractError('NATIVE_PROVIDER_UNSUPPORTED')
            folder = under_work(local_path(directory))
            folder.mkdir(parents=True, exist_ok=True)
            target = folder / (material + '.request.json')
            with target.open('x', encoding='utf-8', newline='') as stream:
                stream.write(request_file_text(request))
                stream.flush()
                os.fsync(stream.fileno())

            def notify(state, **fields):
                if progress:
                    progress(state, ai_stage=request['stage'], **fields)

            result['collector'] = wait_for_reply(folder, material, audit_config,
                wait_seconds=min(wait_seconds, remaining), clock=clock, progress=notify,
                verified_identity=identity, return_verified=result)
        except (ContractError, OSError, ValueError, TypeError, KeyError, sqlite3.Error) as error:
            if isinstance(error, FileExistsError):
                error = ContractError('NATIVE_REVIEW_REQUEST_COLLISION')
            fault = failure(error, 'REQUEST_PREPARATION')
            result['collector'] = {'status': fault['code'], 'terminal_error': fault}
        return result

    from .settings import load_config
    return AIResearch(gateway=gateway, identity=identity, clock=clock,
                      limits=Limits(**load_config().get('ai_core',{})), model_view=model_view, packet_directory=directory)


def _select_rows(decisions, reviews, conditional, stage, *, file_mode):
    """Apply ordered AI decisions to the current admission gates.

    This helper is deliberately free of any cutoff/clock policy so the same
    deterministic selection can be replayed for the historical Shortlist and
    for the final revalidated decision set.
    """
    strict_policy = stage.get('handoff_policy') == 'STRICT_RESEARCH_READY_V1'
    strict = {r['card_id']: r for r in reviews if r['stage'] in
              ({'READY_FOR_DEEP', 'FAST_WITH_ROOM'} if strict_policy else DEEP)}
    qualified_conditional = {r['card_id']: r for r in conditional}
    selected = []
    conditional_selected = []
    seen = set()
    reconciled = []
    for decision in decisions:
        cid = decision['id']
        reason = decision['decision']
        selected_target = None
        if reason in {'HANDOFF', 'CONDITIONAL_RESEARCH'}:
            primary=stage.get('primary_families',{}).get(cid)
            target=(cid if decision['interpretation']==primary else
                stage.get('qualified_alternatives',{}).get(cid,{}).get(decision['interpretation']))
            if target not in stage.get('supplied_ids',[]):
                target=None
            if reason == 'CONDITIONAL_RESEARCH':
                row = qualified_conditional.get(target)
            else:
                row = strict.get(target) or qualified_conditional.get(target)
            if row is None:
                reason = 'CURRENT_ADMISSION_GATE'
            elif row['instrument'] in seen:
                reason = 'SHARED_NATIVE_CONTRACT'
            else:
                seen.add(row['instrument'])
                chosen = {**row, 'rank': len(seen), 'ai_reasoning': decision,
                          'reasoning_status': ('FILE_VALIDATED_SHORTLIST' if file_mode
                                               else 'VERIFIED_AI_SHORTLIST')}
                if reason == 'HANDOFF' and target in strict:
                    chosen['next_deep_analyst_question'] = decision['next_question']
                    selected.append(chosen)
                else:
                    chosen['analyst_question'] = decision['next_question']
                    conditional_selected.append(chosen)
                selected_target = target
                reason = 'SELECTED'
        reconciled.append({'card_id': cid, 'disposition': reason, 'reasoning': decision,
            **({'selected_card_id':selected_target} if selected_target else {})})
    return selected, conditional_selected, reconciled


def reconcile(report, research, decisions, reviews, conditional, *, as_of,
              valid_card_ids=None, final_state=None, final_reason=None,
              revalidated_from=None, unresolved=None):
    """Intersect the model's ordered decisions with the current admission gates.

    Legacy calls keep the original whole-review cutoff guard.  A revalidated
    call supplies ``valid_card_ids`` so only decisions whose cards still have
    current evidence survive; unaffected cards are not invalidated by an
    unrelated timeframe rollover.  Accepted rows are never silently dropped:
    every stale or unresolved decision is retained with an explicit disposition.
    """
    status = research.status
    file_mode = research.transport == FILE_TRANSPORT
    stale_reconciled = []
    reconciled = []
    final = status['stages'].get(FINAL, {})
    revalidation_stage = status['stages'].get(REVALIDATION, {})
    if revalidation_stage:
        final = {**final,
            'supplied_ids': sorted(set(final.get('supplied_ids', ()))
                | set(revalidation_stage.get('supplied_ids', ()))),
            'primary_families': {**final.get('primary_families', {}),
                **revalidation_stage.get('primary_families', {})},
            'qualified_alternatives': {**final.get('qualified_alternatives', {}),
                **revalidation_stage.get('qualified_alternatives', {})}}
    if final.get('pending_ids') and final_state is None:
        final_state='AI_RESEARCH_PARTIAL'
        final_reason='SHORTLIST_REVIEW_INCOMPLETE'
    investigation_complete = status.get('closed_investigation_complete', status.get('investigation_complete', True))
    status['current_market_interpretation'] = False
    status.pop('snapshot_research', None)
    if decisions is not None:
        status['snapshot_research'] = {
            'complete': investigation_complete,
            'evidence_as_of_utc': final.get('request_evidence_as_of_utc'),
            'frozen_cutoffs': report.get('frozen_cutoffs', {}),
        }
    if decisions is not None and report.get('mode') == 'LIVE':
        from .screening import closed_cutoff
        closed_cutoffs = {tf: closed_cutoff(as_of, tf) for tf in report['frozen_cutoffs']}
        advanced = closed_cutoffs != report['frozen_cutoffs']
        if report.get('clock_anomalies'):
            status['state'] = 'AI_EVIDENCE_STALE'
            status['stale_reason'] = 'CLOCK_ANOMALY'
            status['snapshot_research']['current_market_freshness'] = {
                'reason': 'CLOCK_UNCERTAINTY',
                'checked_at_utc': as_of,
                'closed_cutoffs': closed_cutoffs,
                'subsequent_observations': 'NOT_EVALUATED',
                'subsequent_applicability': 'UNKNOWN',
            }
            # The validated decisions and citations are already stored in the
            # Shortlist stage. Mark their scope without copying or admitting them.
            reconciled.extend({'card_id': row['id'], 'disposition': 'HISTORICAL_REVIEW_ONLY'}
                              for row in decisions)
            decisions = None
        elif valid_card_ids is None:
            evidence_at = final.get('request_evidence_as_of_utc',
                status['stages'].get(FINAL, {}).get('request_evidence_as_of_utc'))
            lag = (utc(as_of) - utc(evidence_at)).total_seconds()
            if advanced or not 0 <= lag <= research.limits.freshness_seconds:
                status['state'] = 'AI_EVIDENCE_STALE'
                status['stale_reason'] = ('CLOSED_CUTOFF_ADVANCED' if advanced
                    else 'AI_DECISION_OUTSIDE_FRESHNESS_WINDOW')
                status['snapshot_research']['current_market_freshness'] = {
                    'reason': ('CLOCK_UNCERTAINTY' if lag < 0 else
                               'CLOSED_CUTOFF_CHANGED' if advanced else 'FRESHNESS_WINDOW_EXCEEDED'),
                    'checked_at_utc': as_of,
                    'closed_cutoffs': closed_cutoffs,
                    'subsequent_observations': 'NOT_EVALUATED',
                    'subsequent_applicability': 'UNKNOWN',
                }
                # The validated decisions and citations are already stored in the
                # Shortlist stage. Mark their scope without copying or admitting them.
                reconciled.extend({'card_id': row['id'], 'disposition': 'HISTORICAL_REVIEW_ONLY'}
                                  for row in decisions)
                decisions = None
        else:
            kept = []
            for decision in decisions:
                if decision['id'] in valid_card_ids:
                    kept.append(decision)
                else:
                    stale_reconciled.append({'card_id': decision['id'],
                        'disposition': 'STALE_EVIDENCE',
                        'reason': 'CUTOFF_ADVANCED_WITHOUT_CURRENT_REVALIDATION',
                        'reasoning': decision})
            decisions = kept
            if stale_reconciled:
                status['stale_decisions'] = stale_reconciled
            if not decisions and stale_reconciled:
                status['state'] = 'AI_EVIDENCE_STALE'
                status['stale_reason'] = 'ALL_DECISIONS_REQUIRE_CURRENT_REVALIDATION'
                decisions = None
    if decisions is not None and not investigation_complete:
        status['state'] = 'AI_INVESTIGATION_INCOMPLETE'
        decisions = None
    if decisions is not None:
        status['state'] = final_state or 'AI_RESEARCH_COMPLETE'
        status['current_market_interpretation'] = (report['mode'] == 'LIVE'
            and status['state'] == 'AI_RESEARCH_COMPLETE')
        if final_reason:
            status['reason'] = final_reason
        selected, conditional_selected, reconciled = _select_rows(
            decisions, reviews, conditional, final, file_mode=file_mode)
        if status['state'] == 'AI_RESEARCH_PARTIAL':
            pending_ids=list(final.get('pending_ids', ()))
            provisional_handoffs=[{**row,'reasoning_status':'PROVISIONAL_PARTIAL_SHORTLIST_REVIEW'}
                for row in selected]
            provisional_conditional=[{**row,'reasoning_status':'PROVISIONAL_PARTIAL_SHORTLIST_REVIEW'}
                for row in conditional_selected]
            for row in reconciled:
                if row.get('disposition') == 'SELECTED':
                    row['disposition'] = 'PROVISIONAL_PARTIAL_REVIEW'
            status['partial_shortlist_review']={'status':'VALIDATED_SUBSET_PENDING_REMAINDER',
                'accepted_card_ids':[row['id'] for row in decisions],
                'pending_card_ids':pending_ids,'trade_authorization':False}
            report['partial_shortlist_review']={'status':'VALIDATED_SUBSET_PENDING_REMAINDER',
                'accepted_decisions':deepcopy(decisions),'pending_card_ids':pending_ids,
                'provisional_handoffs':provisional_handoffs,
                'provisional_conditional_candidates':provisional_conditional,
                'trade_authorization':False}
            selected=[]
            conditional_selected=[]
        reconciled.extend(stale_reconciled)
        for cid, reason in (unresolved or {}).items():
            reconciled.append({'card_id': cid, 'disposition': 'UNRESOLVED_REVALIDATION',
                'reason': reason})
        inverse = {new: old for old, new in (revalidated_from or {}).items()}
        for row in list(reconciled):
            if row['card_id'] in inverse:
                marker = {'card_id': inverse[row['card_id']],
                    'disposition': 'REVALIDATED_CURRENT_EVIDENCE',
                    'reasoning': row['reasoning'],
                    'revalidated_card_id': row['card_id']}
                if 'selected_card_id' in row:
                    marker['selected_card_id'] = row['selected_card_id']
                reconciled.append(marker)
    else:
        selected = []
        conditional_selected = []
        if final_state == 'AI_REVALIDATION_INCOMPLETE' and status['state'] != 'AI_EVIDENCE_STALE':
            status['state'] = final_state
            if final_reason:
                status['reason'] = final_reason
        reconciled.extend(stale_reconciled)
        reconciled.extend({'card_id': cid, 'disposition': 'UNRESOLVED_REVALIDATION',
            'reason': reason} for cid, reason in (unresolved or {}).items())
    # Every reviewed card needs a disposition even when no verified AI decision
    # set was available, so downstream consideration records never miss one.
    reviewed = ({r['card_id'] for r in reconciled}
        | {r['selected_card_id'] for r in reconciled if 'selected_card_id' in r})
    omitted = set(r['card_id'] for r in reviews) - reviewed
    reconciled.extend({'card_id': cid, 'disposition': 'NOT_REVIEWED_BY_VERIFIED_AI'}
        for cid in sorted(omitted))
    status['reconciliation'] = reconciled
    review_by_id={r['card_id']:r for r in reviews}
    status['watches'] = [{'card_id':row['card_id'], 'native_symbol':review_by_id[row['card_id']]['instrument'],
        'stage':row['reasoning']['stage'], 'next_question':row['reasoning']['next_question']}
        for row in reconciled if row['disposition']=='WATCH' and row['card_id'] in review_by_id
        and review_by_id[row['card_id']]['stage'] not in {'LATE','INVALIDATED'}]
    report['shortlist'] = selected
    report['conditional_research_candidates'] = conditional_selected
    if file_mode:
        status['provider_attempts'] = None
        if isinstance(report.get('consultant'), dict):
            report['consultant']['observed_model_attempts'] = None
    report['llm_calls'] = None if file_mode else status['provider_attempts']
    report['llm_status'] = status['state']
    discovery_reply = status['stages'].get(DISCOVERY, {}).get('reply')
    if isinstance(discovery_reply, dict) and isinstance(discovery_reply.get('market_view'), dict):
        report['ai_market_view'] = discovery_reply['market_view']
    report['empty_shortlist_reason'] = (None if selected or conditional_selected else
        'AI_NO_QUALIFIED_HANDOFF_IN_REVIEWED_EVIDENCE' if status['state'] == 'AI_RESEARCH_COMPLETE'
        else (status.get('reason') or status['state']))
    if status['state'] in {'AI_REVALIDATION_PARTIAL','AI_REVALIDATION_INCOMPLETE'}:
        report['partial_reason'] = status.get('reason') or status['state']
    report['ai_research'] = status
    if status['state'] != 'AI_RESEARCH_COMPLETE' and report['operation_status'] != 'BLOCKED_OR_UNQUALIFIED':
        report['operation_status'] = ('PARTIAL' if status['state'] in
            {'AI_RESEARCH_PARTIAL','AI_REVALIDATION_PARTIAL','AI_REVALIDATION_INCOMPLETE'}
            else 'AI_REQUIRED_INCOMPLETE')


def _method_projection(value):
    """Send a bounded excerpt with explicit omissions and the full value hash."""
    if len(encode(value, compact=True)) <= 2400:
        return {'value': value, 'scope': 'COMPLETE_SELECTED_METHOD_VALUE'}
    def excerpt(item, depth):
        if hasattr(item, '__dataclass_fields__'):
            item = asdict(item)
        if isinstance(item, dict):
            if depth >= 4:
                return {k:v for k,v in item.items() if k in {'kind','stage','known_at','direction','lo','hi'}}
            return {k: excerpt(v, depth + 1) for k, v in item.items()
                    if k not in {'source_ids','defining_ids','unknowns','evidence_ids'}}
        if isinstance(item, (list, tuple)):
            significant = [v for v in item if isinstance(v, dict) and (v.get('timeline') or v.get('events'))]
            return [excerpt(v, depth + 1) for v in (significant or item)[-2:]]
        return item
    result = excerpt(value, 0)
    if len(encode(result, compact=True)) > 2400:
        if isinstance(result, list):
            result = result[-1:]
        if isinstance(result, dict):
            result = {k:v for k,v in result.items() if len(encode(v, compact=True)) <= 500}
    return {'value': result if len(encode(result, compact=True)) <= 2400 else None,
            'scope': 'RECENT_METHOD_EXCERPT', 'value_sha256': digest(encode(value).encode())}


def _observation_reference_ids(value):
    """Read only explicit reference links, never infer a match from prices."""
    from .structures import Reference, StructuralEvent

    if isinstance(value, Reference):
        return {value.id}
    if isinstance(value, StructuralEvent):
        return {value.reference_id}
    if isinstance(value, dict):
        ids = set()
        if isinstance(value.get('reference_id'), str):
            ids.add(value['reference_id'])
        for item in value.values():
            ids.update(_observation_reference_ids(item))
        return ids
    if isinstance(value, (list, tuple)):
        return set().union(*(_observation_reference_ids(item) for item in value))
    return set()


def _investigation_link(hypothesis, citations, fact, observation_references, reason):
    original = sorted(key for key in hypothesis['support'] if
                      citations[key].get('scope') == 'FROZEN_REFERENCE')
    if fact is None:
        correspondence, uncertainty = 'NO_OBSERVATION', reason or 'SOURCE_UNAVAILABLE'
    elif not original:
        correspondence, uncertainty = 'ORIGINAL_REFERENCE_UNSPECIFIED', 'QUESTION_RELEVANCE_UNVERIFIED'
    elif len(original) != 1:
        correspondence, uncertainty = 'ORIGINAL_REFERENCE_AMBIGUOUS', 'QUESTION_RELEVANCE_UNVERIFIED'
    elif not observation_references:
        correspondence, uncertainty = 'OBSERVATION_REFERENCE_UNSPECIFIED', 'QUESTION_RELEVANCE_UNVERIFIED'
    elif original[0] not in observation_references:
        correspondence, uncertainty = 'DIFFERENT_REFERENCE', 'QUESTION_REMAINS_UNANSWERED'
    else:
        correspondence, uncertainty = 'SAME_REFERENCE', 'SEQUENCE_AND_INTERPRETATION_UNVERIFIED'
    return {'question_id': fact_id(hypothesis), 'original_reference_ids': original,
            'observation_reference_ids': sorted(observation_references or ()),
            'reference_correspondence': correspondence, 'remaining_uncertainty': uncertainty}


def _investigation_reference_ids(investigation):
    """Return only explicit frozen-reference IDs tied to a question."""
    citations = investigation.get('origin_citations', {})
    references = set()
    for citation_id in investigation.get('original_reference_ids', ()):
        citation = citations.get(citation_id)
        reference = citation.get('reference') if isinstance(citation, dict) else None
        reference_id = reference.get('id') if isinstance(reference, dict) else None
        if isinstance(reference_id, str):
            references.add(reference_id)
    return references


def live_specialist_acquisition(status):
    """What specialist information was asked for, reused, partial or refused.

    An empty result is reported explicitly: the Shortlist stage must be able to
    say that a source was never consulted instead of implying it agreed.
    """
    return {'evidence': list(status.get('live_specialist_evidence', ())),
        'faults': list(status.get('live_specialist_faults', ())),
        'partial_fact_ids': list(status.get('live_specialist_partial_fact_ids', ()))}


def shortlist_assessment_evidence(discovery_rows, supplied_ids, investigations):
    """Build the Shortlist evidence map from the linked investigation entries.

    This is the exact material the existing FINAL stage receives. A partial
    observation is included under an explicit context-only status so the model
    can reason about uncertainty without seeing it as a qualified method result.
    """
    baseline = next(r for r in discovery_rows.values() if r['id'] in supplied_ids)
    baseline_id = next(iter(baseline['citations']))
    assessment_evidence = {baseline_id: baseline['citations'][baseline_id]}
    for investigation in investigations:
        if investigation.get('evidence_id'):
            assessment_evidence[investigation['evidence_id']] = {
                'hypothesis': investigation['hypothesis'], 'status': investigation['status']}
        context_id = investigation.get('context_evidence_id')
        if context_id:
            observation = investigation.get('context_observation') or {}
            qualified = observation.get('complete') is True and observation.get('qualification') == 'QUALIFIED'
            assessment_evidence[context_id] = {
                'hypothesis': investigation['hypothesis'],
                'status': ('CONTEXT_ONLY_QUALIFIED_OBSERVATION' if qualified
                           else 'CONTEXT_ONLY_PARTIAL_OR_UNQUALIFIED_OBSERVATION'),
                'observation': observation}
    return assessment_evidence


def _reclaim_test(entry, fact, complete_results=None):
    """Use the first decisive event from a complete supplied selected-window result."""
    if fact is None or entry['reference_correspondence'] != 'SAME_REFERENCE':
        return {'observed_outcome': 'UNRESOLVED'}
    if complete_results is None:
        if fact.value.get('scope') != 'COMPLETE_SELECTED_METHOD_VALUE':
            return {'observed_outcome': 'UNRESOLVED'}
        complete_results = fact.value['value']
    reference_id, = entry['original_reference_ids']
    reference = entry['origin_citations'][reference_id]['reference']
    start = fact.value.get('selected_window_start')
    if (start is None or utc(start) > utc(reference['known_at'])
            or utc(reference['available_at']) > utc(reference['known_at'])):
        return {'observed_outcome': 'UNRESOLVED'}
    results = [row for row in complete_results if row['reference_id'] == reference_id]
    if len(results) != 1:
        return {'observed_outcome': 'UNRESOLVED'}
    for event in results[0]['timeline']:
        if (event['reference_id'] != reference_id or utc(event['occurred_to']) > utc(fact.window_end)
                or utc(event['occurred_to']) <= utc(reference['known_at'])):
            return {'observed_outcome': 'UNRESOLVED'}
        if event['kind'] in {'RECLAIM', 'LATER_OUTSIDE_ACCEPTANCE'}:
            return {'observed_outcome': 'SUPPORTED' if event['kind'] == 'RECLAIM' else 'CONTRADICTED',
                    'event': {key: event[key] for key in ('id', 'kind', 'reference_id', 'occurred_to')}}
    return {'observed_outcome': 'UNRESOLVED'}


def _opposing_response_test(entry, fact, complete_results=None):
    """Resolve the first opposing response vs later acceptance after one reclaim.

    This verifies a question about an observed sequence, not a complete F4
    formation or future reversal. Preserve later events after its resolution.
    """
    try:
        return _opposing_response_test_checked(entry, fact, complete_results)
    except (ContractError, KeyError, TypeError, ValueError):
        return {'observed_outcome':'UNRESOLVED'}


def _opposing_response_test_checked(entry, fact, complete_results=None):
    unresolved = {'observed_outcome':'UNRESOLVED'}
    if fact is None or entry.get('reference_correspondence') != 'SAME_REFERENCE':return unresolved
    if complete_results is None:
        if fact.value.get('scope') != 'COMPLETE_SELECTED_METHOD_VALUE':return unresolved
        complete_results = fact.value['value']
    if len(entry.get('original_reference_ids', ())) != 1:return unresolved
    reference_id, = entry['original_reference_ids']
    reference = entry['origin_citations'][reference_id]['reference']
    start = fact.value.get('selected_window_start')
    if (start is None or utc(start)>utc(reference['known_at'])
            or utc(reference['available_at'])>utc(reference['known_at'])):return unresolved
    results = [row for row in complete_results if row['reference_id'] == reference_id]
    if len(results) != 1:return unresolved
    timeline = results[0]['timeline']; previous = utc(reference['known_at'])
    for event in timeline:
        t = utc(event['occurred_to'])
        if (event['reference_id'] != reference_id or t < previous or t <= utc(reference['known_at'])
                or t > utc(fact.window_end) or not event.get('id')):return unresolved
        previous = t
    reclaimed = None
    for index, event in enumerate(timeline):
        if event['kind'] == 'RECLAIM' and reclaimed is None:reclaimed = utc(event['occurred_to'])
        elif event['kind'] == 'LATER_OUTSIDE_ACCEPTANCE' and reclaimed is None:return unresolved
        elif reclaimed is not None and utc(event['occurred_to']) > reclaimed and event['kind'] in {
                'OPPOSING_INITIATIVE','LATER_OUTSIDE_ACCEPTANCE'}:
            fields = ('id','kind','reference_id','occurred_to')
            return {'observed_outcome':'SUPPORTED' if event['kind']=='OPPOSING_INITIATIVE' else 'CONTRADICTED',
                    'event':{key:event[key] for key in fields},
                    'subsequent_events':[{key:later[key] for key in fields} for later in timeline[index+1:]]}
    return unresolved


def reserve_opportunity_history(research, hypotheses, *, capacity, selected, fetch_selected):
    """Let verified model questions allocate existing history before reconstruction."""
    allocated, deferred, names = set(), set(), []
    for hypothesis in _investigation_order(research, hypotheses):
        if hypothesis['question'] != 'VERIFY_METHOD_SEQUENCE':
            continue
        origin = research.discovery_rows[hypothesis['row_id']]
        key = origin['native_symbol'], origin['timeframe']
        if key not in allocated and key not in selected:
            if len(allocated) >= capacity or research._processing_remaining() <= 0:
                deferred.add(key)
                continue
            allocated.add(key)
            fetch_selected((key[0],), requested_tf=key[1])
        if key in selected and key[0] not in {'BTCUSDT', 'ETHUSDT'} and key[0] not in names:
            names.append(key[0])
    return names, deferred


def _investigation_order(research, hypotheses):
    used = Counter()
    turns = []
    for index, hypothesis in enumerate(hypotheses):
        symbol = research.discovery_rows[hypothesis['row_id']]['native_symbol']
        turns.append((used[symbol], index, hypothesis))
        used[symbol] += 1
    return [hypothesis for _, _, hypothesis in sorted(turns)]


def specialist_points(report, members, *, as_of, mode):
    """Reuse observed official readings under their original scope and freshness."""
    from .method_engine import specialist_method
    from .research import Fact

    points = {}
    def record(symbol, method, value, units, source, checksum, stamp, received, age):
        if symbol not in members or not 0 <= (utc(as_of) - utc(stamp)).total_seconds() <= age:
            return
        if not utc(stamp) <= utc(received) <= utc(as_of):
            return
        measurement = 'AI_METHOD_' + method
        fact = Fact(fact_id(symbol, method, stamp, checksum), members[symbol],
            measurement, value, units, 'CURRENT', stamp, stamp, received, received,
            source, checksum, 'EXACT_REPORTED', True, 'QUALIFIED', mode, age,
            cluster='SPECIALIST_POINT')
        key = symbol, method
        if key not in points or utc(points[key].received_at) < utc(received):
            points[key] = fact

    for depth in report.get('economic_observations', ()):
        observed = specialist_method('M25', snapshot=depth)
        if observed['status'] == 'COMPUTED':
            record(depth['native_symbol'], 'M25', {**observed, 'scope': 'CURRENT_DISPLAYED_BOOK_ONLY'},
                depth['units'], 'OFFICIAL_BINANCE_DISPLAYED_DEPTH', depth['source_hash'],
                depth['time'], depth['received'], 30)
    for oi in report.get('specialist_observations', ()):
        if oi.get('native_oi') and oi.get('oi_value_usdt'):
            record(oi['native_symbol'], 'M26', {'native_oi': oi['native_oi'][-1],
                'reported_oi_value_usdt': oi['oi_value_usdt'][-1],
                'scope': 'NATIVE_OI_POINT; NO_ALIGNED_MARK_DECOMPOSITION_OR_POSITION_SIDE'},
                'NATIVE_OI_AND_REPORTED_USDT', 'OFFICIAL_BINANCE_NATIVE_OI', oi['source_hash'],
                oi['time'], oi['received'], 600)
    for symbol, rows in report.get('current_economics', {}).items():
        for row in rows:
            if 'lastFundingRate' in row.get('values', {}):
                record(symbol, 'M27', {'lastFundingRate': row['values']['lastFundingRate'],
                    'scope': 'REPORTED_LAST_FUNDING_RATE_FIELD; NO_SETTLEMENT_OR_ALIGNED_HISTORY_CLAIM'},
                    'RATE_FRACTION', 'OFFICIAL_BINANCE_PREMIUM_INDEX', row['source_response_sha256'],
                    row['source_time_utc'], row['received_at_utc'], 90)
    return points


LIVE_SPECIALIST_METHODS = {'M22': 'orderflow_read', 'M26': 'market_derivatives',
                           'M27': 'market_derivatives', 'M29': 'market_relationships'}


def live_specialist_observations(hypotheses, rows, members, *, client, as_of, mode,
                                 existing_points=None, existing_specialist=None,
                                 force=False):
    """Acquire only the live Basis observations a validated question needs.

    Method-required evidence comes from the validated hypothesis itself, not
    from a remembered request: an M22 row needs executed flow and an M26/M27 row
    needs the current derivatives point whatever objective the model chose,
    while M29 still requires the current-point objective. A measurement that is
    already answered, or an operation that already failed for the same symbol
    and timeframe, is skipped, so one unavailable source is never re-asked
    inside the same run.

    The ordinary planner/consumer/Fact/Shortlist contracts are reused. One raw
    response is requested at most once per run (run-local cache) and may yield
    several qualified facts. Missing, partial or malformed responses become
    explicit faults; they never abort the independent investigations. Returns
    specialist, point, context, partial, evidence and fault maps.
    """
    from datetime import timedelta
    from .method_engine import analyze_specialist_envelope
    from .research import Fact
    from .specialists import (ORDERFLOW_TIMEFRAMES, RELATIONSHIP_TIMEFRAMES,
        SpecialistEnvelope, live_aggregate_bins, orderflow_flow_totals,
        derivatives_observation, relationships_observation)
    from .transport import ProviderError

    specialist, points, context, partials, evidence, faults = {}, {}, {}, [], [], []
    # Reuse only source-qualified facts that still match this run's scope and
    # cutoff. A remembered key alone does not establish a current observation.
    cutoffs = {(row.get('native_symbol'), row.get('timeframe')): row.get('cutoff')
               for row in rows.values() if isinstance(row, dict)}
    existing_points = {key: value for key, value in
        (existing_points.items() if isinstance(existing_points, dict) else ())
        if isinstance(key, tuple) and len(key) == 2 and isinstance(value, Fact)
        and value.mode == mode and value.timeframe == 'CURRENT'
        and value.usable(as_of=as_of, native_symbol=key[0], qualified=True)}
    existing_specialist = {key: value for key, value in
        (existing_specialist.items() if isinstance(existing_specialist, dict) else ())
        if isinstance(key, tuple) and len(key) == 4 and isinstance(value, Fact)
        and value.mode == mode and cutoffs.get(key[:2]) is not None
        and value.usable(as_of=as_of, native_symbol=key[0], qualified=True,
                         cutoff=cutoffs[key[:2]])}
    answered_flow = {key[:3] for key in existing_specialist}
    unavailable = set()
    cache = getattr(client, '_live_raw_cache', None)
    if cache is None:
        cache = {}
        try:
            setattr(client, '_live_raw_cache', cache)
        except (AttributeError, TypeError):
            pass

    def available():
        remaining = getattr(getattr(client, 'http', None), 'remaining', 1)
        return remaining is None or remaining >= 1

    def acquire(key, tool, arguments):
        if key in cache:
            return cache[key]
        if not available():
            raise ProviderError('REQUEST_BUDGET_EXHAUSTED')
        before = len(getattr(getattr(client, 'http', None), 'receipts', ()))
        data = client.call(tool, arguments)
        receipts = list(getattr(getattr(client, 'http', None), 'receipts', ()))[before:]
        receipt = receipts[-1] if receipts else {}
        if not receipt.get('response_sha256') or not receipt.get('received_at_utc'):
            raise ContractError('LIVE_SOURCE_RECEIPT_REQUIRED')
        cache[key] = (data, receipt, arguments)
        return cache[key]

    def fact(symbol, measurement, value, units, timeframe, window_end, received,
             source_id, source_hash, max_age, *, complete=True,
             cluster='SPECIALIST_POINT', fidelity='EXACT_REPORTED'):
        instrument = members[symbol]
        return Fact(fact_id(symbol, measurement, window_end, source_hash, units),
            instrument, measurement, value, units, timeframe, window_end, window_end,
            received, received, source_id, source_hash, fidelity, complete,
            'QUALIFIED' if complete else 'TRIAL', mode, max_age, cluster=cluster)

    def record(tool, symbol, timeframe, arguments, receipt, ids):
        evidence.append({'source_operation': tool, 'native_symbol': symbol,
            'timeframe': timeframe, 'request_scope': arguments,
            'http_status': receipt.get('http_status'), 'elapsed_ms': receipt.get('elapsed_ms'),
            'response_bytes': receipt.get('response_bytes'),
            'response_sha256': receipt.get('response_sha256'),
            'received_at_utc': receipt.get('received_at_utc'), 'mode': mode,
            'fact_ids': sorted(ids)})

    def fault(tool, symbol, timeframe, reason):
        unavailable.add((tool, symbol, timeframe))
        faults.append({'route': 'LIVE_SPECIALIST', 'source_operation': tool,
            'native_symbol': symbol, 'timeframe': timeframe,
            'status': 'UNAVAILABLE_SOURCE', 'reason': reason})

    requested = list(hypotheses or ())
    # A validated closed-history question may request a compatible analytical
    # perspective independently of its initiating family. The need maps to an
    # existing authorized route; the family remains provenance only.
    for item in hypotheses or ():
        if not isinstance(item, dict) or item.get('objective') not in EVIDENCE_NEEDS:
            continue
        need = EVIDENCE_NEEDS[item['objective']]
        if item.get('method') in CLOSED_METHODS:
            requested.append({**item, 'method': need['method'],
                              'objective': 'CHECK_CURRENT_POINT'
                              if need['method'] == 'M29' else item['objective']})
    for hypothesis in requested:
        if not isinstance(hypothesis, dict):
            continue
        origin = rows.get(hypothesis.get('row_id'))
        if not isinstance(origin, dict):
            continue
        symbol, tf, cutoff = (origin.get(key) for key in ('native_symbol', 'timeframe', 'cutoff'))
        if symbol not in members or tf not in {'1m', '15m', '1h', '4h'}:
            continue
        method = hypothesis.get('method')
        family = hypothesis.get('family')
        objective = hypothesis.get('objective')

        if method == 'M22':
            if tf not in ORDERFLOW_TIMEFRAMES:
                fault('orderflow_read', symbol, tf, 'OPERATION_TIMEFRAME_UNSUPPORTED')
                continue
            if (symbol, tf, 'M22') in answered_flow or ('orderflow_read', symbol, tf) in unavailable:
                continue
            key = ('orderflow_read', symbol, tf, cutoff)
            try:
                data, receipt, arguments = acquire(key, 'orderflow_read', {
                    'symbol': symbol, 'exchange': 'binance', 'market': 'futures',
                    'candleTime': int((utc(cutoff) - timedelta(seconds=ORDERFLOW_TIMEFRAMES[tf])).timestamp()),
                    'timeframe': tf, 'levels': 40, 'includeSignals': False})
            except ProviderError as error:
                fault('orderflow_read', symbol, tf,
                      'NOT_REVIEWED_BUDGET' if str(error) == 'REQUEST_BUDGET_EXHAUSTED' else 'PROVIDER_ERROR')
                continue
            except (ContractError, KeyError, TypeError, ValueError, OSError):
                fault('orderflow_read', symbol, tf, 'SOURCE_OR_VALIDATION_FAILURE')
                continue
            received, source_hash = receipt['received_at_utc'], receipt['response_sha256']
            candle = data.get('candle') if isinstance(data, dict) else None
            full_window = bool(isinstance(candle, dict)
                               and utc(candle.get('close')) == utc(cutoff))
            ids = []
            observed = None
            if full_window:
                try:
                    window = live_aggregate_bins(data, instrument=members[symbol],
                        received_at=received, source_hash=source_hash)
                    envelope = SpecialistEnvelope(members[symbol].native_symbol,
                        'BINANCE_USDM', 'LINEAR_USDT_PERPETUAL', 'EXECUTED_BASE',
                        window.start, window.end, window.end, received, received,
                        window.source_hash, 'COMPLETE', 'LIVE',
                        {'tape': window, 'width': window.width, 'origin': window.origin})
                    result = analyze_specialist_envelope('M22', envelope, as_of=received)
                    if result['status'] == 'COMPUTED':
                        value = {'method_version': result['version'],
                                 'observation': result['value'],
                                 'scope': 'LIVE_COMPLETE_AGGREGATE_BINS; CARD_WINDOW; '
                                          'PROVIDER_REPORTED_COMPLETE_TAPE_AND_DISPLAYED_BINS; '
                                          'NOT_TRADE_CHRONOLOGY_OR_ABSORPTION_PROOF'}
                        observed = fact(symbol, 'AI_METHOD_M22', value, 'METHOD_OBSERVATIONS',
                            tf, cutoff, received, 'BASIS_ORDERFLOW_READ', source_hash,
                            86400, cluster='SPECIALIST_ENVELOPE',
                            fidelity='SYNCHRONIZED_REMOTE_RECONSTRUCTION')
                        specialist[(symbol, tf, 'M22', family)] = observed
                        ids.append(observed.id)
                except (ContractError, KeyError, TypeError, ValueError):
                    observed = None
            if observed is None:
                try:
                    totals = orderflow_flow_totals(data, instrument=members[symbol],
                        received_at=received, source_hash=source_hash)
                    complete = totals['complete_window'] is True and full_window
                    totals.update(full_card_window=complete,
                        limitation=('FULL_DISPLAYED_BINS_AND_TAPE_UNAVAILABLE'
                                    if not full_window else 'DISPLAYED_BINS_INCOMPLETE'))
                    window_end = cutoff if complete else str(totals['covered_to'])
                    observed = fact(symbol, 'AI_METHOD_M22', totals, 'EXECUTED_BASE',
                        tf, window_end, received, 'BASIS_ORDERFLOW_READ', source_hash,
                        86400, complete=False, cluster='SPECIALIST_ENVELOPE')
                    context[(symbol, tf, 'M22', family)] = observed
                    partials.append(observed)
                    ids.append(observed.id)
                except (ContractError, KeyError, TypeError, ValueError):
                    observed = None
            if ids and observed is not None:
                record('orderflow_read', symbol, tf, {
                    'candleTime': arguments['candleTime'], 'timeframe': tf,
                    'levels': arguments['levels'], 'includeSignals': False}, receipt, ids)
            if not ids:
                fault('orderflow_read', symbol, tf, 'INCOMPLETE_OR_INVALID_FLOW_EVIDENCE')

        if method in {'M26', 'M27'}:
            if tf not in {'15m', '1h', '4h'}:
                fault('market_derivatives', symbol, tf, 'OPERATION_TIMEFRAME_UNSUPPORTED')
                continue
            if not force and (symbol, method) in existing_points:
                continue
            if ('market_derivatives', symbol, tf) in unavailable:
                continue
            key = ('market_derivatives', symbol, tf)
            try:
                data, receipt, arguments = acquire(key, 'market_derivatives', {
                    'symbol': symbol, 'exchange': 'binance', 'market': 'futures',
                    'timeframe': tf})
            except ProviderError as error:
                fault('market_derivatives', symbol, tf,
                      'NOT_REVIEWED_BUDGET' if str(error) == 'REQUEST_BUDGET_EXHAUSTED' else 'PROVIDER_ERROR')
                continue
            except (ContractError, KeyError, TypeError, ValueError, OSError):
                fault('market_derivatives', symbol, tf, 'SOURCE_OR_VALIDATION_FAILURE')
                continue
            received, source_hash = receipt['received_at_utc'], receipt['response_sha256']
            try:
                observed = derivatives_observation(data, instrument=members[symbol],
                    received_at=received, source_hash=source_hash)
            except (ContractError, KeyError, TypeError, ValueError):
                fault('market_derivatives', symbol, tf, 'INVALID_DERIVATIVES_FIELDS')
                continue
            if method == 'M26':
                value = {name: observed[name] for name in ('open_interest',
                    'open_interest_notional', 'open_interest_units', 'open_interest_trend', 'scope')}
                value['limitations'] = ['POINT_NOT_DATED_SERIES',
                    'NO_ALIGNED_MARK_OR_MULTIPLIER_DECOMPOSITION',
                    'POSITION_DIRECTION_NOT_IDENTIFIABLE']
                units, age = 'NATIVE_OI_AND_REPORTED_USDT', 600
            else:
                value = {name: observed[name] for name in
                    ('funding', 'basis_percent', 'taker_delta', 'scope')}
                value['limitations'] = ['RATE_KIND_OR_ALIGNED_MARK_INDEX_NOT_SUPPLIED',
                    'BASIS_PERCENT_IS_A_PROVIDER_FIELD_NOT_A_TIMED_PAIR',
                    'INTERVAL_IS_FUNDING_CADENCE_NOT_AGGREGATION_SCOPE']
                units, age = 'FUNDING_RATE_AND_BASIS_PERCENT', 90
            current = fact(symbol, 'AI_METHOD_' + method, value, units, 'CURRENT',
                observed['as_of'], received, 'BASIS_MARKET_DERIVATIVES', source_hash, age)
            points[(symbol, method)] = current
            record('market_derivatives', symbol, tf, {'timeframe': tf}, receipt, [current.id])

        if method == 'M29' and objective == 'CHECK_CURRENT_POINT':
            if tf not in RELATIONSHIP_TIMEFRAMES:
                fault('market_relationships', symbol, tf, 'OPERATION_TIMEFRAME_UNSUPPORTED')
                continue
            if not force and (symbol, 'M29') in existing_points:
                continue
            if ('market_relationships', symbol, tf) in unavailable:
                continue
            benchmark = 'BTCUSDT' if symbol != 'BTCUSDT' else 'ETHUSDT'
            if benchmark not in members:
                fault('market_relationships', symbol, tf, 'BENCHMARK_NOT_ELIGIBLE')
                continue
            symbols = [symbol, benchmark]
            key = ('market_relationships', symbol, tf, benchmark)
            try:
                data, receipt, arguments = acquire(key, 'market_relationships', {
                    'symbols': symbols, 'benchmark': benchmark, 'exchange': 'binance',
                    'market': 'futures', 'timeframe': tf, 'bars': 120, 'rollingWindow': 20})
            except ProviderError as error:
                fault('market_relationships', symbol, tf,
                      'NOT_REVIEWED_BUDGET' if str(error) == 'REQUEST_BUDGET_EXHAUSTED' else 'PROVIDER_ERROR')
                continue
            except (ContractError, KeyError, TypeError, ValueError, OSError):
                fault('market_relationships', symbol, tf, 'SOURCE_OR_VALIDATION_FAILURE')
                continue
            received, source_hash = receipt['received_at_utc'], receipt['response_sha256']
            try:
                observed = relationships_observation(data,
                    instruments={name: members[name] for name in symbols},
                    benchmark=benchmark, received_at=received, source_hash=source_hash)
            except (ContractError, KeyError, TypeError, ValueError):
                fault('market_relationships', symbol, tf, 'INVALID_RELATIONSHIP_FIELDS')
                continue
            current = fact(symbol, 'AI_METHOD_M29', observed,
                'COMPARATIVE_RETURN_DIAGNOSTICS', 'CURRENT', observed['to_utc'], received,
                'BASIS_MARKET_RELATIONSHIPS', source_hash,
                max(3600, 2 * RELATIONSHIP_TIMEFRAMES[tf]))
            points[(symbol, 'M29')] = current
            record('market_relationships', symbol, tf, {
                'symbols': symbols, 'benchmark': benchmark, 'timeframe': tf,
                'bars': 120, 'rollingWindow': 20}, receipt, [current.id])

    for item in hypotheses or ():
        if not isinstance(item, dict) or item.get('objective') not in EVIDENCE_NEEDS:
            continue
        need = EVIDENCE_NEEDS[item['objective']]
        if item.get('method') not in CLOSED_METHODS:
            continue
        origin = rows.get(item.get('row_id'), {})
        symbol, tf, family = origin.get('native_symbol'), origin.get('timeframe'), item['family']
        if need['method'] == 'M22':
            key = (symbol, tf, need['method'], family)
            observed = (specialist.get(key) or
                        (existing_specialist.get(key) if isinstance(existing_specialist, dict) else None)
                        or context.get(key))
        else:
            key = (symbol, need['method'])
            observed = points.get(key) or (existing_points.get(key) if isinstance(existing_points, dict) else None)
        if observed is not None:
            context[(symbol, tf, item['method'], family)] = observed
            context[(symbol, tf, need['method'] + '@CONTEXT', family)] = observed
    return specialist, points, context, partials, evidence, faults


def investigate_opportunities(research, hypotheses, *, capacity, fetch_selected, selected,
                              members, facts, clock, mode, reconstructions=None,
                              points=None, specialist=None, context=None, deferred=(),
                              client=None, as_of=None):
    from datetime import timedelta
    from .method_engine import evaluate_methods
    from .observations import WIDTHS, iso_seconds
    from .query_planner import QueryPlanner
    from .research import Fact
    from .structures import equal_level_references, swing_references

    points = dict(points or {})
    specialist = dict(specialist or {})
    context = dict(context or {})
    if client is not None and mode == 'LIVE':
        observed_specialists, observed_points, observed_context, partials, live_evidence, live_faults = \
            live_specialist_observations(hypotheses, research.discovery_rows, members,
                client=client, as_of=as_of or clock(), mode=mode, existing_points=points,
                existing_specialist=specialist)
        # A newly acquired qualified observation replaces an expired one;
        # valid existing facts were already reused without a new request.
        specialist.update(observed_specialists)
        points.update(observed_points)
        context.update(observed_context)
        research.status.setdefault('live_specialist_evidence', []).extend(live_evidence)
        research.status.setdefault('live_specialist_faults', []).extend(live_faults)
        research.status.setdefault('live_specialist_partial_fact_ids', []).extend(
            item.id for item in partials)

    planner = QueryPlanner(budgets={'broad': 0, 'targeted': research.question_limit,
                                   'exception': 0, 'watch': 0},
                           byte_budget=65536 * research.question_limit)
    history = set()
    method_results = {}
    observation_references = {}
    reclaim_results = {}
    selected_names = []

    def calculate(query):
        key = query.native_symbol, query.timeframe
        name, tf = key
        if reconstructions is None:
            fetch_selected((name,), requested_tf=tf)
        if key not in selected:
            raise ContractError('OFFLINE_SOURCE_UNAVAILABLE')
        bars, source = selected[key]
        if len(bars) < 34 or bars[0].open_ms > int(utc(query.start).timestamp()*1000):
            raise ContractError('INSUFFICIENT_HISTORY')
        if reconstructions is not None:
            if key not in reconstructions:
                raise ContractError('SELECTED_RECONSTRUCTION_UNAVAILABLE')
            method_results[key] = reconstructions[key]
        if key not in method_results:
            benchmark = selected.get(('BTCUSDT', tf))
            tick = members[name].tick_size
            at = clock()
            refs = [*swing_references(bars, tick, as_of=at), *equal_level_references(bars, tick, as_of=at)]
            bundle = evaluate_methods(bars, tick, cutoff=query.end, as_of=at, references=refs,
                                      benchmark=benchmark[0] if benchmark else None)
            method_results[key] = {m['method_id']: m for m in bundle}
        method = method_results[key][query.fact.removeprefix('AI_METHOD_')]
        stamp = source['receipt']['received_at_utc']
        response_hash = source['source_response_sha256']
        qualified = method['status'] in {'COMPUTED', 'NO_EVENT_IN_COMPLETE_WINDOW'}
        summary = {'method_status': method['status'], 'method_version': method['version'],
                   'reason': method['reason'], 'formation_qualification': 'SELECTED_OBSERVATIONS_ONLY',
                   **_method_projection(method['value'])}
        if method['method_id'] == 'M05':
            summary['selected_window_start'] = iso_seconds(bars[0].open_ms // 1000)
        observation_id = fact_id(query.key, response_hash)
        if method['method_id'] == 'M05':
            reclaim_results[observation_id] = method['value']
        observation_references[observation_id] = _observation_reference_ids(method['value'])
        return Fact(observation_id, members[name], query.fact, summary, query.units,
                    tf, query.end, stamp, stamp, stamp, query.source_id, response_hash,
                    'EXACT_REPORTED', qualified, 'QUALIFIED' if qualified else 'UNQUALIFIED',
                    mode, 2 * WIDTHS[tf])

    for hypothesis in _investigation_order(research, hypotheses):
        origin = research.discovery_rows[hypothesis['row_id']]
        name, tf, cutoff = (origin[k] for k in ('native_symbol', 'timeframe', 'cutoff'))
        key = name, tf
        within_time = (research.started is not None and research._processing_remaining() > 0)
        closed = hypothesis['question'] == 'VERIFY_METHOD_SEQUENCE'
        new_history = closed and key not in selected and key not in history
        if not within_time or (new_history and (key in deferred or
                reconstructions is None and len(history) >= capacity)):
            answer = {'status': 'NOT_REVIEWED_BUDGET', 'reason': 'TARGETED_HISTORY_OR_WALL_BUDGET'}
        else:
            if new_history:
                history.add(key)
            width = WIDTHS[tf] if tf in WIDTHS else {'1m': 60, '5m': 300}.get(tf)
            start = (utc(cutoff) - timedelta(seconds=34 * width)).isoformat()
            answer = planner.opportunity(hypothesis, origin, start=start, as_of=clock(),
                                         adapter=calculate, clock=clock, points=points, specialist=specialist)
        if reconstructions is not None and closed and answer['status'] == 'UNKNOWN':
            method = reconstructions.get(key, {}).get(hypothesis['method'])
            if method and method['status'] not in {'COMPUTED', 'NO_EVENT_IN_COMPLETE_WINDOW'}:
                answer['reason'] = method['reason'] or method['status']
        entry = {'hypothesis': dict(hypothesis),
                 'native_symbol': name, 'timeframe': tf, 'cutoff': cutoff,
                 'origin_citations': {i: origin['citations'][i] for i in
                                      [*hypothesis['support'], *hypothesis['contradiction']]},
                 'status': answer['status'], 'reason': answer.get('reason')}
        fact = answer.get('fact')
        refs = observation_references.get(fact.id) if fact else None
        if refs is None and fact:
            refs = _observation_reference_ids(fact.value)
        entry.update(_investigation_link(hypothesis, entry['origin_citations'], fact, refs, entry['reason']))
        if hypothesis.get('objective') == 'TEST_SAME_REFERENCE_RECLAIM':
            entry['reclaim_test'] = _reclaim_test(entry, fact, reclaim_results.get(fact.id) if fact else None)
        elif hypothesis.get('objective') == 'TEST_OPPOSING_RESPONSE_AFTER_RECLAIM':
            entry['response_test'] = _opposing_response_test(entry, fact, reclaim_results.get(fact.id) if fact else None)
        entry['analytical_resolution'] = ('INTERPRETATION_PENDING' if fact and
            entry['reference_correspondence'] != 'DIFFERENT_REFERENCE' else 'UNRESOLVED')
        if fact:
            facts[fact.id] = fact
            entry.update(evidence_id=fact.id, observation=_projection(fact, full=bool(research.model_view)),
                         cache_reused=answer['cache_reused'])
        partial = context.get((name, tf, hypothesis['method'], hypothesis['family']))
        if isinstance(partial, Fact):
            facts[partial.id] = partial
            entry['context_evidence_id'] = partial.id
            entry['context_observation'] = _projection(partial, full=bool(research.model_view))
        if key in selected and name not in selected_names and name not in {'BTCUSDT', 'ETHUSDT'}:
            selected_names.append(name)
        research.status['investigations'].append(entry)
    research.status['planner_audit'] = planner.audit
    closed = [item for item in research.status['investigations']
              if item['hypothesis']['question'] == 'VERIFY_METHOD_SEQUENCE']
    if research.model_view:
        outcomes = research.status['investigations']
        verified = {'VERIFIED_SOURCE_OBSERVATION', 'VERIFIED_POINT_OBSERVATION'}
        answers = sum(item['status'] in verified for item in outcomes)
        complete = all(item['status'] in verified for item in outcomes)
        research.status['investigation_complete'] = complete
        research.status['investigation_scope'] = ('COMPLETE' if complete else 'DEGRADED' if answers else 'FAILED')
        research.status['closed_investigation_complete'] = all(
            item['status'] == 'VERIFIED_SOURCE_OBSERVATION' for item in closed)
    else:
        research.status['investigation_complete'] = not closed or any(
            r['status'] == 'VERIFIED_SOURCE_OBSERVATION' for r in closed)
    return selected_names
