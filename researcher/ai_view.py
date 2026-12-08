"""Versioned model presentation of an independently verified canonical request."""
from collections import Counter, defaultdict
from copy import deepcopy
import re

from .contracts import ContractError, encode
from .settings import ROOT

VIEW = 'openbot.ai-research.view.v2'
REPLY = 'openbot.ai-research.reply.v2'
SHARED_SHORTLIST = 'SHARED_SHORTLIST_LITERALS_V1'
SHORTLIST_LEGEND = (
    'This packet shares byte-identical records (~B aliases in shared_records) and repeated text '
    '(~V aliases in shared_values). Read an alias as its exact literal entry, including any numbers '
    'and evidence links inside a shared record. The entries in the two legends are literal. '
    'These aliases are never citations. Card and evidence IDs, ownership and chronology are unchanged.'
)
_SHORTLIST_SECTIONS = ('dossiers', 'facts', 'provenance', 'method_definitions', 'method_availability',
    'investigations', 'assessment_evidence')
_DISCOVERY_SECTIONS = ('observations', 'price_precursors', 'facts', 'provenance',
                       'method_definitions', 'context', 'families')
GUIDANCE = ROOT / '.agents/skills/market-research-review/ai-core-v2.md'
OBJECTIVES = {'TEST_FORMATION', 'DISTINGUISH_RIVAL', 'CHECK_SOURCE_SCOPE', 'CHECK_CURRENT_POINT',
              'COMPARE_EXECUTED_PARTICIPATION', 'COMPARE_RELATIVE_PERFORMANCE',
              'COMPARE_DERIVATIVES_CONTEXT'}
_HASH = re.compile(r'[a-f0-9]{64}')
_UTC = re.compile(r'\d{4}-\d{2}-\d{2}T[0-9:.]+(?:Z|[+]00:00)')


def _table(records):
    """Group only identical column sets. A missing key never becomes null."""
    groups = defaultdict(list)
    for record in records:
        columns = tuple(sorted(record))
        groups[columns].append([record[key] for key in columns])
    return [{'columns': columns, 'rows': rows} for columns, rows in groups.items()]


def _labels(ids, prefix):
    return {key: f'{prefix}{index:02d}' for index, key in enumerate(dict.fromkeys(ids), 1)}


def alias_map(request):
    evidence = request['evidence']
    rows = [row['id'] for row in evidence]
    if len(rows) != len(set(rows)):
        raise ContractError('AGENT_INPUT_ALIAS_COLLISION')
    seen = {}
    for row in evidence:
        for key, fact in sorted(row['citations'].items()):
            encoded = encode(fact, compact=True)
            if key in seen and seen[key] != encoded:
                raise ContractError('AGENT_INPUT_ALIAS_COLLISION')
            seen[key] = encoded
    if seen.keys() & request.get('assessment_evidence', {}).keys():
        raise ContractError('AGENT_INPUT_ALIAS_COLLISION')
    observed = {}
    for investigation in request.get('investigations', ()):
        key = investigation.get('evidence_id')
        if key is None:
            if ('observation' in investigation or investigation.get('status') in
                    {'VERIFIED_SOURCE_OBSERVATION', 'VERIFIED_POINT_OBSERVATION'}):
                raise ContractError('AGENT_INPUT_INVESTIGATION_LINK')
            continue
        if key not in request.get('assessment_evidence', {}) or 'observation' not in investigation:
            raise ContractError('AGENT_INPUT_INVESTIGATION_LINK')
        identity = encode([investigation.get(field) for field in
                          ('native_symbol', 'status', 'observation')], compact=True)
        if key in observed and observed[key] != identity:
            raise ContractError('AGENT_INPUT_ALIAS_COLLISION')
        observed[key] = identity
    prefix = 'R' if request['stage'] == 'DISCOVERY' else 'C'
    # Distinct prefixes stop even a same-position citation crossing stages.
    citations = _labels((key for row in evidence for key in sorted(row['citations'])),
                        'D' if prefix == 'R' else 'E')
    assessment = _labels(sorted(request.get('assessment_evidence', {})), 'A')
    scopes = {row['id']: {citations[key]: key for key in row['citations']} for row in evidence}
    return _labels(rows, prefix), citations, assessment, scopes


def _share_literals(view, section_names):
    """Keep the same evidence in context, using references only for exact repeats."""
    sections = {key: view[key] for key in section_names}
    records = {}
    counts = Counter()
    literal_text = set()

    def visit(value):
        if isinstance(value, dict):
            key = encode(value, compact=True)
            records[key] = value
            counts[key] += 1
            for item in value.values():
                visit(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                visit(item)
        elif isinstance(value, str):
            literal_text.add(value)

    def aliases(counts, prefix, limit, minimum):
        # Charge for the legend entry and the alias in every use.
        def savings(item):
            literal, count = item
            return (len(literal.encode()) - 6) * (count - 1) - 8

        ranked = sorted((item for item in counts.items() if savings(item) >= minimum),
                        key=lambda item: (-savings(item), item[0]))
        result = {}
        index = 0
        for literal, _ in ranked[:limit]:
            while True:
                index += 1
                name = f'~{prefix}{index:02d}'
                if name not in literal_text:
                    result[literal] = name
                    break
        return result

    visit(sections)
    record_aliases = aliases(counts, 'B', 16, 60)
    text_counts = Counter()

    def share(value, *, collect):
        if isinstance(value, dict):
            if collect:
                ref = record_aliases.get(encode(value, compact=True))
                if ref:
                    return ref
            return {key: share(item, collect=collect) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [share(item, collect=collect) for item in value]
        if isinstance(value, str):
            if collect:
                # Numeric strings and short labels stay directly in their rows.
                if len(value) >= 16 and any(char.isalpha() for char in value):
                    text_counts[value] += 1
            else:
                return text_aliases.get(value, value)
        return value

    shared_sections = share(sections, collect=True)
    text_aliases = aliases(text_counts, 'V', None, 60)
    return {**view, **share(shared_sections, collect=False),
            'shared_records': {alias: records[key] for key, alias in record_aliases.items()},
            'shared_values': {alias: literal for literal, alias in text_aliases.items()}}


def _share_shortlist_literals(view):
    return _share_literals(view, _SHORTLIST_SECTIONS)


def analytical_view(request):
    rows, _, assessment, scopes = alias_map(request)
    discoveries = request['stage'] == 'DISCOVERY'
    provenance_hashes = {}
    provenance = {}
    references = {}
    timestamps = {}

    def render(value):
        if isinstance(value, dict):
            return {render(key): render(item) for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))}
        if isinstance(value, (list, tuple)):
            return [render(item) for item in value]
        if isinstance(value, str):
            if _HASH.fullmatch(value):
                return provenance_hashes.setdefault(value, f'P{len(provenance_hashes) + 1:02}')
            if not discoveries and _UTC.fullmatch(value):
                return timestamps.setdefault(value, f'T{len(timestamps) + 1:02}')
        return value

    fact_fields = {'source_hashes', 'received_at', 'source_id', 'response_hash',
        'known_at', 'available_at', 'cutoff', 'window_end', 'formula_version', 'formula_sha256',
        'qualification', 'fidelity', 'scope', 'complete', 'units', 'timeframe'}
    price_rows = []
    linked_facts = {}
    dossiers = {}
    observations = []
    def link(base, body):
        owner = base.pop('owner')
        fact = {**base, **body}
        key = encode(fact, compact=True)
        linked_facts.setdefault(key, {**fact, 'owners': []})['owners'].append(owner)

    for row in request['evidence']:
        label = rows[row['id']]
        local = {key: alias for alias, key in scopes[row['id']].items()}
        summary = {key: value for key, value in row.items() if key not in {
            'id', 'citations', 'reference', 'formation_citations', 'event_order', 'rivals',
            'qualified_alternatives'}}
        if discoveries:
            observations.append({'row': label, **render(summary)})
        else:
            ref = row['reference']
            group = row['native_symbol'], row['timeframe'], ref['id']
            reference = references.setdefault(group, f'V{len(references) + 1:02}')
            if group not in dossiers:
                dossiers[group] = {'reference': reference, 'native_symbol': row['native_symbol'],
                    'timeframe': row['timeframe'], **render({key: val for key, val in ref.items()
                    if key != 'id'}), 'cards': []}
            summary = {key: value for key, value in summary.items() if key not in {'native_symbol', 'timeframe'}}
            summary['formation_citations'] = [local[key] for key in row['formation_citations']]
            summary['event_order'] = [local[key] for key in row['event_order']]
            summary['rivals'] = [{**rival, **{key: [local[item] for item in rival[key]]
                for key in ('supporting_ids', 'contradicting_ids')}} for rival in row['rivals']]
            summary['qualified_alternatives'] = {family: rows[key] for family, key in
                row.get('qualified_alternatives', {}).items()}
            dossiers[group]['cards'].append({'card': label, **render(summary)})
        for key in sorted(row['citations']):
            value = row['citations'][key]
            # An ID is citable only via this explicit owner/id pair.
            base = {'owner': label, 'cite': local[key]}
            if not isinstance(value, dict):
                link(base, {'observation': render(value)})
                continue
            metadata = render({k: v for k, v in value.items() if k in fact_fields})
            if metadata:
                meta_key = encode(metadata, compact=True)
                base['provenance'] = provenance.setdefault(meta_key, (f'S{len(provenance)+1:02}', metadata))[0]
            body = {k: v for k, v in value.items() if k not in fact_fields}
            if value.get('scope') == 'BASIS_PRICE_PRECURSOR' and set(body) == {'values'}:
                price_rows.append({**base, **body['values']})
            else:
                link(base, render(body))
    view = {'schema_version': VIEW, 'stage': request['stage'],
        'mode': request['mode'], 'evidence_as_of_utc': request['evidence_as_of_utc'],
        'trade_authorization': False, 'horizon_hours': request['horizon_hours'],
        'families': _table(request['families']), 'method_definitions': _table(request['registry']),
        'context': render(request['context']), 'omitted_count': request['omitted_count'],
        'facts': _table(linked_facts.values()), 'provenance': _table({'provenance': label, **metadata}
            for label, metadata in provenance.values())}
    if discoveries:
        view.update(observations=_table(observations), price_precursors=_table(price_rows),
            question_limit=request['question_limit'], cutoffs=request.get('cutoffs', {}),
            coverage=request.get('view_coverage', {}))
    else:
        investigations = []
        observations_by_citation = set()
        for index, item in enumerate(request.get('investigations', ()), 1):
            entry = deepcopy(item)
            if request.get('investigation_reply_policy') in {
                    'M05_RECLAIM_V1', 'M05_SEQUENCE_V2',
                    'AI_INTERPRETATION_V3', 'AI_INTERPRETATION_V4'}:
                entry['question_id'] = f'Q{index:02}'
            key = entry.pop('evidence_id', None)
            if key in assessment:
                entry['cite'] = assessment[key]
                if key in observations_by_citation:
                    entry.pop('observation', None)
                observations_by_citation.add(key)
            investigations.append(render(entry))
        used = {item.get('cite') for item in investigations}
        view.update(dossiers=list(dossiers.values()), investigations=investigations,
            method_availability=_table(request.get('method_availability', ())),
            assessment_evidence=[{'cite': label, 'observation': render(request['assessment_evidence'][key])}
                for key, label in assessment.items() if label not in used])
        view['times_utc'] = {alias: time for time, alias in timestamps.items()}
        view['investigation_scope'] = request.get('investigation_scope')
        if 'live_specialist_acquisition' in request:
            view['live_specialist_acquisition'] = render(request['live_specialist_acquisition'])
    if 'shortlist_layout' in request:
        if discoveries or request['shortlist_layout'] != SHARED_SHORTLIST:
            raise ContractError('NATIVE_REVIEW_REQUEST_HASH')
        return _share_literals(view, _SHORTLIST_SECTIONS)
    if discoveries and request.get('input_budget_policy') == 'FILE_ANALYTICAL_INPUT_V2':
        return _share_literals(view, _DISCOVERY_SECTIONS)
    return view


def normalize_citations(row, scope):
    """Expand only exact aliases visible in this row. The caller validates roles and duplicates."""
    for field in ('support', 'contradiction'):
        aliases = row.get(field)
        if not isinstance(aliases, list) or any(not isinstance(key, str) or key not in scope for key in aliases):
            raise ContractError('AGENT_REPLY_CITATION')
        row[field] = [scope[key] for key in aliases]


def stage_guidance(stage, canonical_bytes):
    shared, discovery, final, guides = canonical_bytes.decode('utf-8').split('\n@@\n')
    return '\n'.join((shared, discovery if stage == 'DISCOVERY' else final, guides))
