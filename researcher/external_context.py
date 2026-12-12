"""Optional Researcher-reported context. This module performs no acquisition."""
from datetime import datetime, timedelta, timezone
import re
from urllib.parse import parse_qsl, urlsplit

from .contracts import ContractError, encode, utc
from .diagnostic_export import PRIVATE_KEYS, sanitize
from .research import fact_id

MAX_BYTES = 64 * 1024  # Compact file and sidecar envelope, independent of the research packet.
SCHEMA = 'openbot.external-context.rolling.v1'
KIND = 'EXTERNAL_CONTEXT'
SECTIONS = ('background', 'evolution', 'current', 'latest', 'upcoming', 'synthesis')
SOURCE_FIELDS = {'url', 'publisher', 'retrieved_at', 'fact'}
OPTIONAL_SOURCE_FIELDS = {'event_kind', 'event_at', 'published_at', 'verification', 'uncertainty'}


SOURCE_CONTEXT_FIELDS = ('scope', 'units', 'estimate_status', 'asset_relevance')


def _require(condition):
    if not condition:
        raise ContractError('EXTERNAL_CONTEXT_CONTRACT')


def _text(value):
    _require(isinstance(value, str) and value.strip() and
             all(c.isprintable() or c in '\r\n\t' for c in value))
    return sanitize(' '.join(value.split()))


def _timestamp(value, field):
    try:
        stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if stamp.utcoffset() is not None:
            return stamp.astimezone(timezone.utc)
    except (AttributeError, ValueError, OverflowError):
        pass
    raise ContractError('EXTERNAL_CONTEXT_INVALID_' + field.upper())


def _source(raw, as_of):
    _require(isinstance(raw, dict) and SOURCE_FIELDS <= raw.keys()
             <= SOURCE_FIELDS | OPTIONAL_SOURCE_FIELDS | {'event_timezone', *SOURCE_CONTEXT_FIELDS})
    url = raw['url']
    _require(isinstance(url, str) and url.isascii() and
             not re.search(r'[\s\\<>"\x00-\x1f\x7f]', url) and sanitize(url) == url)
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ''
    except ValueError:
        raise ContractError('EXTERNAL_CONTEXT_CONTRACT') from None
    _require(parsed.scheme in ('https', 'http') and parsed.netloc.lower() == host
             and re.fullmatch(r'(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]*', host)
             and not host.endswith(('.local', '.internal', '.localhost'))
             and not any(key.lower() in PRIVATE_KEYS for key, _ in parse_qsl(parsed.query)))
    retrieved = _timestamp(raw['retrieved_at'], 'retrieved_at')
    published = _timestamp(raw['published_at'], 'published_at') if raw.get('published_at') is not None else None
    event = _timestamp(raw['event_at'], 'event_at') if raw.get('event_at') is not None else None
    kind = raw.get('event_kind', 'UNKNOWN')
    verification = raw.get('verification', 'SOURCE_REPORTED')
    _require(kind in ('OCCURRED', 'SCHEDULED', 'UNKNOWN') and
             verification in ('SOURCE_REPORTED', 'PRIMARY_SOURCE_CONFIRMED'))
    if retrieved > utc(as_of):
        raise ContractError('EXTERNAL_CONTEXT_RETRIEVED_AT_IN_FUTURE')
    if published is not None and published > retrieved:
        raise ContractError('EXTERNAL_CONTEXT_PUBLISHED_AFTER_RETRIEVAL')
    if event is not None and event > retrieved and kind != 'SCHEDULED':
        raise ContractError('EXTERNAL_CONTEXT_FUTURE_EVENT_REQUIRES_SCHEDULED')
    zone = raw.get('event_timezone')
    return {'url': url, 'publisher': _text(raw['publisher']), 'event_kind': kind,
            'event_at': event.isoformat() if event is not None else None,
            'published_at': published.isoformat() if published is not None else None,
            'retrieved_at': retrieved.isoformat(), 'event_timezone': _text(zone) if zone is not None else None,
            'fact': _text(raw['fact']), 'verification': verification,
            'uncertainty': _text(raw['uncertainty']) if raw.get('uncertainty') is not None else None,
            **{key:_text(raw[key]) for key in SOURCE_CONTEXT_FIELDS if key in raw}}


def _bounded(value):
    _require(len(encode(value, compact=True).encode()) <= MAX_BYTES)


def read_rolling(record, as_of):
    """Return validated factual records without carrying forward old interpretation."""
    _bounded(record)
    _require(record.get('schema_version') == SCHEMA and
             isinstance(record.get('items'), dict) and
             isinstance(record.get('job_id'), str) and
             isinstance(record.get('revision'), str) and re.fullmatch('[0-9a-f]{64}', record['revision']))
    result = {}
    for key, raw in record['items'].items():
        row = _source(raw, as_of)
        _require(key == fact_id(KIND, row) and row == raw)
        result[key] = row
    return result


def accept(raw, known, as_of, request_id):
    """Validate the whole optional contribution before admitting any of it."""
    _bounded(raw)
    _require(isinstance(raw, dict) and set(raw) <=
             {'status', 'sections', 'executive', 'sources', 'reuse', 'limitation'})
    status = raw.get('status')
    _require(status in ('AVAILABLE', 'PARTIAL', 'UNAVAILABLE'))
    sections, sources, reuse = raw.get('sections', {}), raw.get('sources', []), raw.get('reuse', [])
    _require(isinstance(sections, dict) and sections.keys() <= set(SECTIONS) and
             isinstance(sources, list) and isinstance(reuse, list) and
             all(isinstance(key, str) and key in known for key in reuse))
    rows = {}
    for ordinal, item in enumerate(sources, 1):
        try:
            row = _source(item, as_of)
        except ContractError as error:
            raise ContractError(f'{error}:sources[{ordinal}]') from None
        rows[fact_id(KIND, row)] = row
    cited = list(dict.fromkeys([*rows, *reuse]))
    limitation = _text(raw['limitation']) if 'limitation' in raw else None
    if status == 'UNAVAILABLE':
        _require(not (cited or sections or 'executive' in raw) and limitation)
    else:
        _require(cited and (status != 'PARTIAL' or limitation))
    return ({'status': status, 'sections': {k: _text(v) for k, v in sections.items()},
             'executive': _text(raw.get('executive')) if cited else None, 'limitation': limitation,
             'evidence_ids': cited, 'request_id': request_id, 'interpretation': 'RESEARCHER_ASSESSMENT',
             'source_verification_authority': 'RESEARCHER_REPORTED'}, rows)


def freshness(row, as_of):
    now = utc(as_of)
    boundary = now - timedelta(hours=72)
    retrieved = utc(row['retrieved_at'])
    event = utc(row['event_at']) if row['event_at'] is not None else None
    if retrieved > now:
        return 'NOT_YET_AVAILABLE'
    if row['event_kind'] == 'SCHEDULED' and event is not None:
        if event <= now:
            return 'SCHEDULE_PASSED'
        return 'UPCOMING' if retrieved >= boundary else 'STALE_SCHEDULE'
    stamp = row['event_at'] or row['published_at']
    if retrieved < boundary or (stamp and utc(stamp) < boundary):
        return 'DATED'
    return 'RECENT' if stamp else 'UNKNOWN'


def carry_forward(document, previous):
    """Prepare one bounded cache from a sealed report and earlier source facts."""
    candidates = {**previous, **{key: row['payload'] for key, row in document['evidence'].items()
                                if row['kind'] == KIND}}
    record = {'schema_version': SCHEMA, 'job_id': document['job_id'],
              'revision': document['revision'], 'items': {}}
    items = record['items']
    # Favor freshly retrieved material. Deduplicate repeated captures of the same statement.
    seen = set()
    for key, row in sorted(candidates.items(), key=lambda item: (item[1]['retrieved_at'], item[0]), reverse=True):
        identity = tuple(row[name] for name in ('url', 'event_kind', 'event_at', 'published_at', 'fact'))
        if identity in seen:
            continue
        seen.add(identity)
        items[key] = row
        if len(encode(record, compact=True).encode()) > MAX_BYTES:
            del items[key]
    return record
