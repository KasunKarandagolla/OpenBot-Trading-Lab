"""Typed Session 4 research evidence. No execution or provider write surface."""
from dataclasses import dataclass, fields
import re
from decimal import Decimal
from .contracts import ContractError, Instrument, Fidelity, number, utc, digest, encode


@dataclass(frozen=True)
class Fact:
    id: str
    instrument: Instrument
    measurement: str
    value: object
    units: str
    timeframe: str
    window_end: str
    known_at: str
    available_at: str
    received_at: str
    source_id: str
    response_hash: str
    fidelity: str
    complete: bool
    qualification: str
    mode: str
    max_age_seconds: int
    verdict: str = 'SUPPORTED'
    reason: str | None = None
    cluster: str = 'PRICE_PATH'

    def __post_init__(self):
        Fidelity(self.fidelity)
        if (not all((self.id,self.measurement,self.units,self.source_id,self.response_hash))
                or self.qualification not in {'QUALIFIED','TRIAL','UNQUALIFIED'}
                or self.mode not in {'LIVE','AUTHENTIC_REPLAY','SYNTHETIC'}
                or self.verdict not in {'SUPPORTED','CONTRADICTED','UNKNOWN'}
                or type(self.complete) is not bool or type(self.max_age_seconds) is not int
                or self.max_age_seconds <= 0):
            raise ContractError('FACT_PROVENANCE')
        if not utc(self.window_end)<=utc(self.known_at)<=utc(self.available_at)<=utc(self.received_at):
            raise ContractError('CAUSAL_TIMESTAMP_ORDER')
        if self.value is None and (self.verdict != 'UNKNOWN' or not self.reason):
            raise ContractError('MISSING_VALUE_REQUIRES_REASON')
        if isinstance(self.value,(Decimal,int,float)) and not isinstance(self.value,bool): number(self.value)

    def usable(self, *, as_of, native_symbol=None, venue='BINANCE_USDM', units=None,
               qualified=False, cutoff=None):
        return (self.instrument.venue==venue
            and (native_symbol is None or self.instrument.native_symbol==native_symbol)
            and (units is None or self.units==units)
            and utc(self.received_at)<=utc(as_of)
            and 0<=(utc(as_of)-utc(self.window_end)).total_seconds()<=self.max_age_seconds
            and (cutoff is None or utc(self.window_end)==utc(cutoff))
            and self.complete and self.verdict=='SUPPORTED' and self.value is not None
            and (not qualified or self.qualification=='QUALIFIED'
                 and self.instrument.identity_status=='EXCHANGE_VERIFIED'
                 and self.instrument.captured_at_utc is not None
                 and 0<=(utc(as_of)-utc(self.instrument.captured_at_utc)).total_seconds()<=86400
                 and self.fidelity in {'EXACT_REPORTED','SYNCHRONIZED_REMOTE_RECONSTRUCTION'}))


TERMINAL_RESEARCH_CODES = frozenset({
    'RESEARCH_EVIDENCE_ID_COLLISION', 'IMMUTABLE_REFERENCE_DRIFT',
    'RUN_ABSOLUTE_RUNTIME_LIMIT', 'RUNNER_CANCELLATION_REQUESTED',
})


def fact_id(*parts): return digest(encode(parts).encode())


def same_evidence_value(previous, incoming):
    """Match typed values and their canonical archived JSON representation."""
    return previous == incoming or encode(previous, compact=True) == encode(incoming, compact=True)


class EvidenceConflict(ContractError):
    """An immutable evidence ID was reused with incompatible content."""

    def __init__(self, evidence_id, kind, symbol, timeframe, cutoff, previous, incoming, *, producer):
        super().__init__('RESEARCH_EVIDENCE_ID_COLLISION')
        self.diagnostic = {
            'evidence_id': (evidence_id if re.fullmatch(r'[a-f0-9]{64}', evidence_id)
                            else fact_id(evidence_id)),
            'evidence_type': kind, 'symbol': symbol, 'timeframe': timeframe,
            'cutoff': cutoff, 'identity_producer': producer,
            'existing_sha256': fact_id(previous), 'incoming_sha256': fact_id(incoming),
            'differing_fields': self._changed(previous, incoming),
        }
        for side, record in (('existing', previous), ('incoming', incoming)):
            payload = record.get('payload', record)
            inputs = {key: payload[key] for key in
                      ('evaluation_inputs_sha256', 'source_response_sha256', 'response_hash')
                      if isinstance(payload.get(key), str) and re.fullmatch(r'[a-f0-9]{64}', payload[key])}
            if 'depends_on' in record:
                inputs['dependencies_sha256'] = fact_id(record['depends_on'])
            if inputs:
                self.diagnostic[side + '_inputs'] = inputs

    @staticmethod
    def _changed(previous, incoming):
        changed = []
        for key in sorted(previous.keys() | incoming.keys()):
            if key in previous and key in incoming and same_evidence_value(previous[key], incoming[key]):
                continue
            if key == 'payload' and isinstance(previous.get(key), dict) and isinstance(incoming.get(key), dict):
                changed.extend('payload.' + k for k in EvidenceConflict._changed(previous[key], incoming[key]))
            else:
                changed.append(key if key in _DIAGNOSTIC_FIELDS else 'other')
        return list(dict.fromkeys(changed))


_DIAGNOSTIC_FIELDS = {field.name for field in fields(Fact)} | {
    'kind', 'symbol', 'cutoff', 'payload', 'numbers', 'depends_on', 'nominated', 'valid_until',
    'point_route', 'method', 'status', 'result', 'reference_id', 'formula_version',
    'evaluation_inputs_sha256', 'evaluation_window', 'source_response_sha256', 'claim_scope',
    'open', 'high', 'low', 'close', 'open_ms', 'end', 'source_hash', 'base_volume', 'quote_volume',
    'buy_base', 'buy_quote', 'trades', 'volume_units', 'atr', 'tick', 'lo', 'hi', 'source_ids',
    'dependency_ids', 'available_at', 'direction', 'occurred_from', 'occurred_to', 'evidence',
    'availability_basis', 'formation', 'event_ids', 'candidate_id', 'room_bps', 'gross_room',
}


def register_fact(facts, fact, *, producer):
    previous = facts.get(fact.id)
    if previous is None:
        facts[fact.id] = fact
    elif previous != fact:
        raise EvidenceConflict(fact.id, 'FACT', fact.instrument.native_symbol, fact.timeframe,
                               fact.window_end, vars(previous), vars(fact), producer=producer)
    return fact.id


def cited(ids, facts, *, as_of, native_symbol=None, qualified=False):
    return bool(ids) and all(i in facts and facts[i].usable(as_of=as_of,
        native_symbol=native_symbol,qualified=qualified) for i in ids)
