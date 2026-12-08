"""Self-contained source and deterministic evidence snapshots for offline replay."""
import json
from decimal import Decimal
from pathlib import Path
import re

from .contracts import ContractError, Instrument, digest, encode, utc
from .diagnostic_export import sanitize
from .discovery import implementation_revision, scan_market_research
from .replay import (OfflineClient, ReplayAPI, SyntheticScreen, decode_bars,
                     retained_session5)
from .query_planner import ResearchSources

SCHEMA = 'openbot.offline-evidence.v1'
MAX_BYTES = 100 * 1024 * 1024
GRAPH_BYTES = 32 * 1024 * 1024
OUTPUT_FIELDS = (
    'mode', 'created_at_utc', 'completed_at_utc', 'frozen_cutoffs', 'operation_status',
    'inventory', 'packs', 'offline_price_coverage', 'source_faults', 'selected_research',
    'nominations', 'research_coverage', 'context', 'shortlist', 'watches', 'near_misses',
    'trade_authorization', 'new_orders_created',
)


def fingerprint(value):
    return digest(encode(value, compact=True).encode('utf-8'))


def source_snapshot(api, sources):
    if api.mode == 'AUTHENTIC_REPLAY':
        return {'mode': api.mode, 'original_document': sources.original_document}
    return {
        'mode': api.mode, 'at': api.at, 'inventory_sha256': api.inventory_hash,
        'provenance': sources.provenance, 'instruments': api.instruments,
        'certificates': sources.certificates,
        'samples': [{'symbol': symbol, 'timeframe': tf, 'bars': bars, 'source': source}
                    for (symbol, tf), (bars, source) in api.samples.items()],
    }


def restore_sources(snapshot, config):
    try:
        if snapshot['mode'] == 'AUTHENTIC_REPLAY':
            return retained_session5(raw=snapshot['original_document'].encode('utf-8'), config=config)
        if snapshot['mode'] != 'SYNTHETIC':
            raise ContractError('OFFLINE_ARCHIVE_INPUT')
        at = snapshot['at']
        utc(at)
        instruments = []
        for item in snapshot['instruments']:
            fields = dict(item)
            for name in ('tick_size', 'contract_multiplier'):
                if fields.get(name) is not None:
                    fields[name] = Decimal(fields[name])
            instruments.append(Instrument(**fields))
        names = {i.native_symbol for i in instruments}
        if len(names) != len(instruments):
            raise ContractError('DUPLICATE_INVENTORY_SYMBOL')
        samples = {}
        for sample in snapshot['samples']:
            key = sample['symbol'], sample['timeframe']
            if key in samples:
                raise ContractError('OFFLINE_ARCHIVE_DUPLICATE_SAMPLE')
            series = decode_bars(sample['bars'])
            source = sample['source']
            if (key[0] not in names or (source['native_symbol'], source['timeframe']) != key
                    or any((b.native_symbol, b.timeframe) != key for b in series)):
                raise ContractError('OFFLINE_ARCHIVE_INPUT')
            expected = digest(encode(series).encode('utf-8'))
            if source['source_response_sha256'] != expected or source['receipt']['response_sha256'] != expected:
                raise ContractError('OFFLINE_ARCHIVE_SOURCE_HASH')
            if not series or source['cutoff'] != series[-1].end:
                raise ContractError('OFFLINE_ARCHIVE_INPUT')
            if not utc(source['cutoff']) <= utc(source['receipt']['received_at_utc']) <= utc(at):
                raise ContractError('OFFLINE_ARCHIVE_INPUT')
            samples[key] = series, source
        api = ReplayAPI(at=at, mode='SYNTHETIC', instruments=instruments,
                        samples=samples, inventory_hash=snapshot['inventory_sha256'])
        sources = ResearchSources(mode='SYNTHETIC', certificates=snapshot['certificates'],
                                  screen_source=SyntheticScreen(api))
        sources.provenance = snapshot['provenance']
        return api, OfflineClient(), sources, at, sources.provenance
    except ContractError as error:
        if str(error).startswith('OFFLINE_ARCHIVE_') or str(error) == 'DUPLICATE_INVENTORY_SYMBOL':
            raise
        raise ContractError('OFFLINE_ARCHIVE_INPUT') from error
    except (KeyError, IndexError, TypeError, ValueError, ArithmeticError, AttributeError) as error:
        raise ContractError('OFFLINE_ARCHIVE_INPUT') from error


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ContractError('DUPLICATE_JSON_KEY')
        result[key] = value
    return result


def _invalid_constant(_):
    raise ContractError('NONSTANDARD_JSON_NUMBER')


def read_archive(path):
    with Path(path).open('rb') as stream:
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ContractError('OFFLINE_ARCHIVE_SIZE')
    try:
        record = json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
        payload = record['payload']
        if (payload['schema'] != SCHEMA or record['sha256'] != fingerprint(payload)
                or not {'source', 'implementation_sha256', 'configuration_sha256', 'expected',
                        'pre_reduction_graph', 'graph_sha256'} <= payload.keys()):
            raise ContractError('OFFLINE_ARCHIVE_INTEGRITY')
        return payload
    except ContractError:
        raise
    except (UnicodeError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as error:
        raise ContractError('OFFLINE_ARCHIVE_INTEGRITY') from error


def _outputs(report):
    return {field: report[field] for field in OUTPUT_FIELDS if field in report}


def run_capture(config, adapters, *, progress=None):
    api, client, sources, at, _ = adapters
    graph = {}
    report = scan_market_research(config=config, api=api, client=client, sources=sources,
                                  clock=lambda: at, mode=sources.mode, ledger_path=':memory:',
                                  offline_graph=graph, progress=progress)
    return report, graph


def _check_private(value):
    # The legacy path scrubber mistakes the trailing "s:/" in HTTPS for a
    # drive path. Mask only the scheme in the privacy check, not the archive.
    from json import dumps
    inspection = json.loads(re.sub(r'https?://', 'WEB-SCHEME//', dumps(value), flags=re.I))
    if sanitize(inspection) != inspection:
        raise ContractError('OFFLINE_ARCHIVE_PRIVATE_CONTENT')


def make_archive(config, snapshot, report, graph):
    # Larger sections can be recomputed from the retained input. Keep their
    # independent fingerprints without duplicating hundreds of MB of detail.
    retained_graph = {}
    graph_hashes = {}
    remaining = GRAPH_BYTES
    for name, section in graph.items():
        raw = encode(section, compact=True).encode('utf-8')
        graph_hashes[name] = digest(raw)
        if len(raw) <= remaining:
            retained_graph[name] = json.loads(raw)
            remaining -= len(raw)
    payload = json.loads(encode({
        'schema': SCHEMA, 'implementation_sha256': report['implementation_sha256'],
        'configuration_sha256': fingerprint(config), 'source': snapshot,
        'expected': _outputs(report), 'pre_reduction_graph': retained_graph,
        'graph_sha256': graph_hashes,
        'graph_sections_requiring_recomputation': sorted(graph_hashes.keys() - retained_graph.keys()),
        'scope': 'DETERMINISTIC_OFFLINE_SCAN; NO_REVIEWER_OR_PRIOR_LEDGER_STATE',
    }, compact=True))
    # Check structured content, including the decoded original source document.
    # Reject private content rather than silently rewriting evidence or its hash.
    if payload['source']['mode'] == 'AUTHENTIC_REPLAY':
        _check_private(json.loads(payload['source']['original_document']))
    _check_private(payload)
    record = {'sha256': fingerprint(payload), 'payload': payload}
    if len(encode(record, compact=True).encode('utf-8')) + 1 > MAX_BYTES:
        raise ContractError('OFFLINE_ARCHIVE_SIZE')
    return record


def reproduce_archive(config, path):
    payload = read_archive(path)
    if (payload['configuration_sha256'] != fingerprint(config)
            or payload['implementation_sha256'] != implementation_revision()):
        raise ContractError('OFFLINE_ARCHIVE_VERSION')
    report, graph = run_capture(config, restore_sources(payload['source'], config))
    graph_hashes = {name: fingerprint(section) for name, section in graph.items()}
    retained = payload['pre_reduction_graph']
    if not isinstance(retained, dict):
        raise ContractError('OFFLINE_ARCHIVE_INTEGRITY')
    if (fingerprint(_outputs(report)) != fingerprint(payload['expected'])
            or graph_hashes != payload['graph_sha256']
            or any(fingerprint(section) != graph_hashes.get(name) for name, section in retained.items())
            or payload.get('graph_sections_requiring_recomputation') != sorted(graph_hashes.keys() - retained.keys())):
        raise ContractError('OFFLINE_ARCHIVE_OUTPUT_MISMATCH')
    coverage = report['offline_price_coverage']
    status = {'BLOCKED': 'REPRODUCED_OFFLINE_BLOCKED_OUTCOME',
              'PARTIAL': 'REPRODUCED_OFFLINE_PARTIAL_OUTPUTS',
              'COMPLETE': 'REPRODUCED_OFFLINE_OUTPUTS'}[coverage['scope_status']]
    return {
        'status': status, 'archive_payload_sha256': fingerprint(payload),
        'outputs_sha256': fingerprint(_outputs(report)),
        'pre_reduction_graph_manifest_sha256': fingerprint(graph_hashes),
        'graph_sections_recomputed_from_inputs': payload['graph_sections_requiring_recomputation'],
        'coverage': coverage, 'trade_authorization': report['trade_authorization'],
    }
