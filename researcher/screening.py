"""Bounded, explicit remote partitions and auditable scalar observations.

The R0 path executes the registered finite width probe, not certified CORE or
strategy predicates. Full CORE requirements remain visible and disabled.
"""
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
import time
from typing import Protocol

from .contracts import (ContractError, Evidence, Fidelity, ScanBatchReceipt, digest,
                        encode, number, symbol, utc)
from .observations import WIDTHS, screen_receipt
from .transport import ProviderError


def partitions(names, size=50):
    names = tuple(names)
    if type(size) is not int or not 1 <= size <= 50 or len(names) != len(set(names)):
        raise ContractError("EXPLICIT_PARTITION_MEMBERSHIP")
    for name in names:
        symbol(name)
    return tuple(names[i:i + size] for i in range(0, len(names), size))


def closed_cutoff(at, timeframe):
    width = WIDTHS[timeframe]
    epoch = int(utc(at).timestamp())
    return datetime.fromtimestamp(epoch - epoch % width, timezone.utc).isoformat()


@dataclass(frozen=True)
class RemotePack:
    id: str
    version: str
    timeframe: str
    expression: str
    column_id: str
    units: str
    required_closed_bars: int
    precision_absolute: str
    supported_symbols: tuple[str, ...]
    full_core_qualified: bool = False
    columns: tuple = ()

    @property
    def formula_hash(self):
        return digest(encode(asdict(self)).encode())


class CapabilityRegistry:
    """Only reviewed, versioned finite probes can reach a remote compiler.

    Optional sparse functions do not share a request with this baseline. Adding
    a pack requires code review and tests; it cannot come from provider prose.
    """
    def __init__(self, config):
        self.packs = {}
        for pack_id in ("CORE_1H", "CORE_15M"):
            spec = config["packs"][pack_id]
            column = spec["observation_columns"][0]
            if (not column["observation_probe_enabled"] or column["production_enabled"]
                    or column["schema_test"] != "PASS_SESSION1"
                    or column["source_semantics"] != "PROVIDER_REPORTED_CLOSED_OHLC_WINDOW"
                    or column["required_closed_bars"] != 3
                    or column["expression"] != "(highest(high,3)-lowest(low,3))/close"):
                raise ContractError("UNQUALIFIED_REMOTE_COLUMN")
            self.register(RemotePack(pack_id, spec["version"], spec["timeframe"],
                column["expression"], column["id"], column["units"], column["required_closed_bars"],
                column["precision_absolute"], tuple(config["external_discovery"]["observed_symbols"])))

    def register(self, pack):
        if pack.id in self.packs or pack.full_core_qualified:
            raise ContractError("REMOTE_PACK_REGISTRATION")
        self.packs[pack.id] = pack


class RemoteScreenSource(Protocol):
    def screen(self, names: tuple[str, ...], pack: RemotePack) -> tuple[dict, dict]: ...


class BasisScreenSource:
    """Uses the Session 1 runtime client, session and allowlist unchanged."""
    def __init__(self, client):
        self.client = client
        self.busy_resumptions=0

    def resume_after_busy(self, *, max_wait=60):
        if self.busy_resumptions>=1:return False
        if not self.client.resume_after_cooldown(max_wait=max_wait):return False
        self.busy_resumptions+=1
        return True

    def screen(self, names, pack):
        args = {"exchange": "binance", "market": "futures", "quote": "USDT",
            "manualSymbols": list(names), "universeSize": 20 if len(names) <= 20 else 50,
            "timeframe": pack.timeframe, "lookback": 300, "logic": "all", "limit": 60,
            "rules": [{"left": {"kind": "formula", "expression": c[1]},
                       "operator": "atOrAbove", "right": 0}
                       for c in (pack.columns or ((pack.column_id,pack.expression,pack.units,pack.required_closed_bars),))]}
        before = len(self.client.http.receipts)
        try:
            data = self.client.call("screener_run", args)
        except ProviderError as error:
            if len(self.client.http.receipts) > before:
                raise ProviderError(safe_error(error), {**self.client.http.receipts[-1],
                    'request_dispatched':True}) from None
            raise ProviderError(safe_error(error), {'request_dispatched':False}) from None
        metadata = dict(self.client.http.receipts[-1])
        metadata['request_dispatched']=True
        metadata["schema_sha256"] = digest(encode(self.client.tools["screener_run"]["inputSchema"]).encode())
        return data, metadata


class RequestBudget:
    """Serial pacing, call/byte ceilings, bounded recovery and a quota stop.

    No guessed provider credits. A 429 ends this run, preserving Retry-After
    in the transport receipt; the engine does not sleep and retry the denial.
    """
    def __init__(self, max_calls=None, *, retry_calls=2, interval_seconds=1,
                 max_response_bytes=8 * 1024 * 1024, clock=time.monotonic, sleeper=time.sleep,
                 max_elapsed_seconds=None,runtime_remaining=None):
        if (max_calls is not None and (type(max_calls) is not int or max_calls < 1)
                or type(retry_calls) is not int or not 0 <= retry_calls <= 40
                or max_calls is not None and retry_calls > max_calls or not 0 <= interval_seconds <= 10
                or type(max_response_bytes) is not int or max_response_bytes <= 0):
            raise ContractError("SCREEN_BUDGET_REQUIRED")
        self.max_calls, self.retry_limit = max_calls, retry_calls
        self.interval, self.byte_limit = interval_seconds, max_response_bytes
        self.clock, self.sleeper = clock, sleeper
        self.calls = self.retries = self.bytes = 0
        self.last_started = None
        self.stopped_reason = None
        self.started=self.clock() if max_elapsed_seconds is not None else None
        self.max_elapsed_seconds=max_elapsed_seconds
        self.runtime_remaining=runtime_remaining

    def remaining_seconds(self):
        if self.runtime_remaining is not None:return self.runtime_remaining()
        if self.started is not None:return self.max_elapsed_seconds-(self.clock()-self.started)
        return None

    def capacity_for(self, count=1):
        return self.max_calls is None or self.calls + count <= self.max_calls

    def acquire(self, recovery=False):
        remaining=self.remaining_seconds()
        if remaining is not None and remaining<=0:
            self.stopped_reason='SCREEN_WALL_BUDGET_EXHAUSTED'
        if self.stopped_reason:
            raise ProviderError(self.stopped_reason)
        if not self.capacity_for() or (recovery and self.retries >= self.retry_limit):
            raise ProviderError("REQUEST_BUDGET_EXHAUSTED")
        if self.bytes >= self.byte_limit:
            self.stopped_reason = "RESPONSE_BYTE_BUDGET_EXHAUSTED"
            raise ProviderError(self.stopped_reason)
        if self.last_started is not None:
            delay = self.interval - (self.clock() - self.last_started)
            if delay > 0:
                remaining=self.remaining_seconds()
                if remaining is not None and delay>=remaining:
                    self.stopped_reason='SCREEN_WALL_BUDGET_EXHAUSTED'
                    raise ProviderError(self.stopped_reason)
                self.sleeper(delay)
        self.last_started = self.clock()
        self.calls += 1
        self.retries += int(recovery)

    def record(self, metadata):
        self.bytes += metadata.get("response_bytes") or 0

    def stop(self, reason):
        self.stopped_reason = reason

    def report(self):
        return {"screen_requests_attempted": self.calls, "recovery_requests": self.retries,
            "screen_response_bytes": self.bytes, "screen_request_limit": self.max_calls,
            "min_request_interval_seconds": self.interval, "concurrency": 1,
            "stopped_reason": self.stopped_reason, "charged_quota_units": None,
            "wall_budget_seconds":self.max_elapsed_seconds,
            "elapsed_seconds":self.clock()-self.started if self.started is not None else None,
            "sustainable_cadence": "UNQUALIFIED", "scheduling_enabled": False}


def failed_receipt(names, pack, reason, metadata=None):
    metadata = metadata or {}
    return ScanBatchReceipt("basis", pack.id, pack.timeframe, tuple(names),
        failed_symbols={n: reason for n in names}, provider_error=reason,
        response_bytes=metadata.get("response_bytes") or 0, elapsed_ms=metadata.get("elapsed_ms") or 0,
        source_hash=metadata.get("response_sha256"))


def normalize_screen(names, data, metadata, *, pack, instruments, cutoff):
    """Validate the exact response contract before admitting any scalar.

    Aggregate provider counts include fillers. They cannot certify any missing
    requested ID. Truncated partitions contribute zero qualified observations.
    """
    if pack.columns:
        return normalize_columns(names,data,metadata,pack=pack,instruments=instruments,cutoff=cutoff)
    if not isinstance(data, dict):
        raise ContractError("SCREEN_SCHEMA")
    if "lookback" in data and (type(data["lookback"]) is not int or data["lookback"] != 300):
        raise ContractError("SCREEN_HISTORY_SCOPE_MISMATCH")
    rules = data.get("rules")
    if (not isinstance(rules, list) or len(rules) != 1 or not isinstance(rules[0], dict)
            or not isinstance(rules[0].get("left"), dict) or not isinstance(rules[0].get("right"), dict)
            or not isinstance(rules[0].get("id"), str) or not rules[0]["id"]
            or rules[0].get("left", {}).get("kind") != "formula"
            or rules[0].get("left", {}).get("expression") != pack.expression
            or rules[0].get("operator") != "atOrAbove"
            or rules[0].get("right", {}).get("kind") != "constant"
            or number(rules[0].get("right", {}).get("value")) != 0):
        raise ContractError("RETURNED_FORMULA_MISMATCH")
    for key in ("screened", "evaluated", "returned", "matched", "couldNotEvaluate"):
        if type(data.get(key)) is not int or data[key] < 0:
            raise ContractError("SCREEN_COUNT_SCHEMA")
    if (data["screened"] != data["evaluated"] + data["couldNotEvaluate"]
            or data["matched"] > data["evaluated"] or data["returned"] > data["matched"]
            or (not data.get("truncated") and data["returned"] != data["matched"])):
        raise ContractError("SCREEN_HIDDEN_TRUNCATION_OR_COUNTS")
    # Finite nonnegative pass-through must return every evaluable row, regardless
    # of sort/rank. Empty or negative results cannot mean zero opportunities.
    if data["matched"] != data["evaluated"]:
        raise ContractError("FINITE_EXPORT_DROPPED_EVALUATED_ROWS")
    receipt = screen_receipt(names, data, timeframe=pack.timeframe, metadata=metadata)
    receipt = replace(receipt, method=pack.id)
    rows = {r["symbol"]: r for r in data["results"]}
    observed, valid, failed, cutoffs = [], [], dict(receipt.failed_symbols), {}
    width = WIDTHS[pack.timeframe]
    for name in receipt.evaluated_symbols:
        instrument=instruments[name]
        if (instrument.native_symbol!=name or instrument.venue!="BINANCE_USDM"
                or instrument.quote not in (None,"USDT") or instrument.settlement not in (None,"USDT")
                or instrument.contract_type not in (None,"PERPETUAL")):
            failed[name]="SCREEN_INSTRUMENT_MISMATCH"
            continue
        row = rows[name]
        end = receipt.source_cutoffs[name]
        reason = None
        try:
            value = number(row["values"][0]["left"])
            if (value < 0 or number(row["values"][0]["right"]) != 0
                    or row["values"][0].get("ruleId") != rules[0].get("id")
                    or row["values"][0].get("matched") is not True):
                reason = "INVALID_READING_SEMANTICS"
            elif utc(end) != utc(cutoff):
                reason = "STALE_SOURCE_CUTOFF" if utc(end) < utc(cutoff) else "AFTER_FROZEN_CUTOFF"
            if reason:
                failed[name] = reason
                continue
            if "units" in row["values"][0] and row["values"][0]["units"] != pack.units:
                failed[name] = "MEASUREMENT_UNIT_MISMATCH"
                continue
            returned_bars = row.get("closedBars")
            if "closedBars" in row and (type(returned_bars) is not int or not 0 <= returned_bars <= 300):
                failed[name] = "INVALID_RETURNED_HISTORY"
                continue
            if returned_bars is not None and returned_bars < pack.required_closed_bars:
                failed[name] = "INSUFFICIENT_HISTORY"
                continue
            listing=instrument.onboard_at_utc
            if listing:
                earliest=closed_cutoff(listing,pack.timeframe)
                if (utc(end)-utc(earliest)).total_seconds()<width*pack.required_closed_bars:
                    failed[name]="INSUFFICIENT_HISTORY_SINCE_LISTING"
                    continue
            start = (utc(end) - timedelta(seconds=width)).isoformat()
            # The output timestamp is for the last closed bar. A requested
            # lookback supplies no independent observation of input history.
            evidence = Evidence(id=digest((metadata["response_sha256"] + pack.formula_hash + name).encode()),
                instrument=instrument, measurement_id=pack.column_id, value=value, units=pack.units,
                timeframe=pack.timeframe, window_start_utc=start, window_end_utc=end,
                known_at_utc=metadata["received_at_utc"], available_at_utc=None,
                received_at_utc=metadata["received_at_utc"], provider="basis",
                source_scope="PROVIDER_REPORTED_BINANCE_FUTURES_IDENTITY_UNVERIFIED",
                source_schema_hash=metadata["schema_sha256"], source_response_hash=metadata["response_sha256"],
                formula_hash=pack.formula_hash, complete=False, verdict="SUPPORTED",
                fidelity=Fidelity.EXACT_REPORTED, temporal_status="CLOSED_CURRENT")
            observed.append({**asdict(evidence), "formula_version": pack.version,
                "implementation_feasibility": "NATIVE_REMOTE", "claim_qualification": "UNVERIFIED",
                "independent_source_accuracy": "UNVERIFIED",
                "history_status": "UNVERIFIED_PROVIDER_LOOKBACK" if returned_bars is None else "PROVIDER_REPORTED_CLOSED_BAR_COUNT",
                "required_closed_bars": pack.required_closed_bars, "requested_history_bars": 300,
                "observed_history_bars": returned_bars, "precision_absolute": pack.precision_absolute,
                "requested_cutoff_utc":cutoff,"returned_history_start_utc":None,
                "returned_history_end_utc":None,"availability_basis":"CONSERVATIVE_RECEIPT_KNOWN_BY",
                "window_semantics": "LAST_OUTPUT_BAR; INPUT_HISTORY_NOT_ATTESTED",
                "strategy_predicate": False})
            observed[-1]['source_closed_close']=row.get('last')
            valid.append(name)
            cutoffs[name] = end
        except (ContractError, KeyError, TypeError, ValueError):
            failed[name] = "INVALID_READING_SEMANTICS"
    field_returned=tuple(n for n in receipt.returned_symbols if isinstance(rows[n].get('values'),list)
        and any(isinstance(r,dict) and r.get('ruleId')==rules[0]['id'] for r in rows[n]['values']))
    receipt = replace(receipt, evaluated_symbols=tuple(valid), failed_symbols=failed, source_cutoffs=cutoffs,
                      field_returned_symbols={pack.column_id:field_returned})
    return receipt, observed


def normalize_columns(names,data,metadata,*,pack,instruments,cutoff):
    """Export compatible finite columns, reusing the scalar source validator.

    Keep valid columns even when a neighbor is missing. The receipt's
    evaluated identities still describe complete scalar output rows.
    """
    if (not isinstance(data,dict) or not isinstance(data.get('rules'),list)
            or len(data['rules'])!=len(pack.columns) or not isinstance(data.get('results'),list)):
        raise ContractError('SCREEN_SCHEMA')
    from .core import CORE, EXPORT_SCALE, export_expression
    from .pack_contracts import VERSION as ANALYTICAL_PACK_VERSION
    closes=[j for j,c in enumerate(pack.columns) if c[0]=='close' and c[1]==export_expression(CORE['close'].expression)]
    if any(not isinstance(r,dict) or not isinstance(r.get('id'),str) for r in data['rules']):
        raise ContractError('SCREEN_SCHEMA')
    rule_ids=[r['id'] for r in data['rules']]
    if len(set(rule_ids))!=len(rule_ids):raise ContractError('SCREEN_SCHEMA')
    receipts=[];observed=[];field_failures={}
    for j,(label,expression,units,history) in enumerate(pack.columns):
        rows=[];missing={}
        for row in data['results']:
            if isinstance(row,dict) and row.get('symbol') not in names:
                # Fillers are never admitted observations. Their unavailable
                # optional values cannot poison requested-symbol arithmetic.
                readings=row.get('values',[])
                rows.append({**row,'values':readings[j:j+1] if isinstance(readings,list) else []})
                continue
            if not isinstance(row,dict):
                raise ContractError('SCREEN_SCHEMA')
            readings=row.get('values')
            projected_row={**row,'values':[]}
            if isinstance(readings,list):
                readings=[r for r in readings if isinstance(r,dict)]
                by_id={r.get('ruleId'):r for r in readings if isinstance(r.get('ruleId'),str)}
                value=by_id.get(rule_ids[j])
                if value is None or value.get('left') is None:
                    missing[row.get('symbol')]='MEASUREMENT_UNAVAILABLE'
                if len(by_id)!=len(readings):
                    value=None
                try:
                    close_reading=by_id.get(rule_ids[closes[0]]) if closes else None
                    if close_reading and close_reading.get('left') is not None:
                        close=number(close_reading['left'],positive=True)/EXPORT_SCALE
                        if abs(close-number(row['last']))>D('0.0000500001'):
                            raise ContractError('SOURCE_PRICE_MISMATCH')
                        projected_row['last']=close
                    if value is not None and units=='INTEGER_EVENT_MASK':
                        mask=number(value['left'])
                        if mask!=int(mask) or not 0<=mask<=63:
                            raise ContractError('INVALID_READING_SEMANTICS')
                    if value is not None:projected_row['values']=[value]
                except (ContractError,KeyError,TypeError):
                    pass  # Retain the returned identity and let scalar validation reject the row.
            rows.append(projected_row)
        projected={**data,'rules':[data['rules'][j]],'results':rows}
        scalar=replace(pack,columns=(),expression=expression,column_id=label,units=units,required_closed_bars=history)
        receipt,values=normalize_screen(names,projected,metadata,pack=scalar,instruments=instruments,cutoff=cutoff)
        if label in CORE and expression==export_expression(CORE[label].expression):
            values=[{**o,'value':number(o['value'])/EXPORT_SCALE,'encoded_provider_value':o['value'],
                'export_scale':EXPORT_SCALE,'precision_absolute':'1e-10',
                'export_rounding':'PROVIDER_4_DECIMALS_BEFORE_SCALE_DECODE'} for o in values]
            if label=='quote_rvol32':
                values=[{**o,'value':o['value']-1 if o['value']>0 else None,
                    'verdict':'SUPPORTED' if o['value']>0 else 'UNKNOWN',
                    'null_reason':None if o['value']>0 else 'ZERO_QUOTE_VOLUME_BASELINE',
                    'participation_not_required_for_price_family':True} for o in values]
        elif pack.version in {'packs-6a.1',ANALYTICAL_PACK_VERSION}:
            from .pack_contracts import column_by_export
            column=column_by_export(expression)
            if column:
                decoded=[]
                for o in values:
                    value=number(o['value'])/EXPORT_SCALE
                    if column.encoding=='POSITIVE_MINUS_ONE':value=value-1 if value>0 else None
                    decoded.append({**o,'value':value,'encoded_provider_value':o['value'],
                        'export_scale':EXPORT_SCALE,'verdict':'UNKNOWN' if value is None else 'SUPPORTED',
                        'null_reason':column.null if value is None else None,'production_qualified':False})
                values=decoded
        failures=dict(receipt.failed_symbols)
        for name,reason in missing.items():
            if failures.get(name)=='INVALID_SCALAR_OR_CLOCK' and not receipt.truncated:
                failures[name]=reason
        if j in closes:
            reported_closes = {row['symbol']:row['last'] for row in data['results']
                               if row.get('symbol') in names and 'last' in row}
            for o in values:
                o['source_reported_closed_close'] = reported_closes.get(o['instrument']['native_symbol'])
        for o in values:
            if o['value'] is None:
                failures[o['instrument']['native_symbol']]=o['null_reason']
        field_failures[label]=failures
        receipts.append(receipt);observed.extend(values)
    required_fields = set(field_failures) - {'quote_rvol32'} or set(field_failures)
    valid=set(names)-set().union(*(set(field_failures[f]) for f in required_fields))
    errors={n:reason for label in required_fields for n,reason in field_failures[label].items()}
    receipt=replace(receipts[0],evaluated_symbols=tuple(n for n in names if n in valid),
                    failed_symbols={n:errors.get(n,'INCOMPLETE_CORE_ROW') for n in names if n not in valid},
                    source_cutoffs={n:t for r in receipts for n,t in r.source_cutoffs.items() if n in valid},

                    field_failures=field_failures,
                    field_returned_symbols={label:r.field_returned_symbols[label]
                                           for label,r in zip(field_failures,receipts)})
    return receipt,observed


def calculation_report(receipt, pack, *, provider_counts=None):
    return {**asdict(receipt), "calculation_id": pack.column_id, "formula_version": pack.version,
        "formula_sha256": pack.formula_hash, "implementation_feasibility": "NATIVE_REMOTE",
        "fidelity": "EXACT_REPORTED", "qualification": "UNVERIFIED",
        "independent_source_accuracy": "UNVERIFIED", "valid_remote_core_evaluated": 0,
        "history_status": "UNVERIFIED_PROVIDER_LOOKBACK", "matched_symbols": None,
        "measurement_validated_symbols": list(receipt.evaluated_symbols),
        "missing_symbols": [n for n in receipt.requested_symbols if n not in receipt.returned_symbols],
        "provider_aggregate_counts_including_fillers": provider_counts,
        "zero_opportunities_established": False}


def field_coverage(result, eligible):
    """Reconcile scalar coverage against exact eligible identities."""
    requested=set(result['requested_symbols'])
    returned=set(result['returned_symbols'])
    rows=result['measurements']
    output={}
    for label,units in result['column_units'].items():
        faults={};field_returned=set()
        for batch in result.get('calculation_coverage',()):
            faults.update(batch.get('failed_symbols',{}))
            faults.update(batch.get('field_failures',{}).get(label,{}))
        for batch in result.get('attempts',()):
            field_returned.update(batch.get('field_returned_symbols',{}).get(label,()))
        observed={n for n,r in rows.items() if label in r['values']}
        valid={n for n in observed if rows[n]['values'][label] is not None}
        states={}
        for n in eligible:
            if n in valid:continue
            if n in observed:
                field=rows[n]['fields'][label]
                states[n]=field.get('fault_code') or field.get('null_reason') or 'MEASUREMENT_UNAVAILABLE'
            else:
                states[n]=faults.get(n) or result.get('not_evaluated_reasons',{}).get(n) or 'NOT_ASSESSED'
        unavailable={'MEASUREMENT_UNAVAILABLE','INSUFFICIENT_HISTORY','INSUFFICIENT_HISTORY_SINCE_LISTING','ZERO_QUOTE_VOLUME_BASELINE',
                     'ZERO_BASELINE_UNKNOWN','ZERO_PATH_UNKNOWN','ZERO_PRIOR_ATR_UNKNOWN',
                     'UNDEFINED_CALCULATION_INPUT'}
        local={n for n in observed if rows[n]['fields'][label].get('provider')=='binance'}
        output[label]={'eligible':len(eligible),'requested':len(requested|local),
            'returned':len(observed | field_returned),'returned_symbols':sorted(observed | field_returned),
            'evaluated':len(valid),'valid_symbols':sorted(valid),
            'local_complement_symbols':sorted(local),'missing':len(requested-returned),
            'unavailable_symbols':sorted(n for n in states if states[n] in unavailable),
            'unavailable':sum(reason in unavailable for reason in states.values()),
            'failed':sum(n in requested and reason not in unavailable for n,reason in states.items()),
            'unsupported':sum(reason=='UNVERIFIED_PROVIDER_SYMBOL_SCOPE' for reason in states.values()),
            'unassessed_symbols':sorted(set(eligible)-requested-observed),
            'not_evaluated':len(states),'missing_reasons':states,'units':units}
    return output


class PartitionEngine:
    def __init__(self, source: RemoteScreenSource, budget: RequestBudget, *, partition_size=50,deferred_tool_recovery=False,
                 transient_recovery=False,unavailable_reason=None,anchor_first_response=False,max_pack_seconds=None,
                 minimum_anchor_cutoff=None,transport_remaining=None):
        partitions((), partition_size)
        self.source, self.budget, self.partition_size = source, budget, partition_size
        self.deferred_tool_recovery=deferred_tool_recovery
        self.transient_recovery=transient_recovery
        self.unavailable_reason=unavailable_reason
        self.anchor_first_response=anchor_first_response
        self.max_pack_seconds=max_pack_seconds
        self.minimum_anchor_cutoff=minimum_anchor_cutoff
        self.transport_remaining=transport_remaining

    def run(self, inventory, pack, cutoff):
        work=self._partitions(inventory,pack,cutoff)
        while True:
            try:next(work)
            except StopIteration as done:return done.value

    def run_interleaved(self, inventory, packs, cutoffs, *, after_first_round=None):
        """Advance one mandatory partition per timeframe before retry work."""
        work=[];retries=[]
        results={}
        for pack in packs:
            tf=pack.timeframe
            lane=self._partitions(inventory,pack,cutoffs[tf],defer_retries=True)
            try:
                phase,anchor=next(lane)
                if anchor:cutoffs.update({t:closed_cutoff(anchor['frozen_cutoff'],t) for t in cutoffs})
                (work if phase=='primary' else retries).append((tf,lane))
            except StopIteration as done:
                results[tf]=done.value
        if after_first_round is not None:after_first_round()
        while work:
            pending=[]
            for tf,lane in work:
                try:
                    phase,_=next(lane)
                    (pending if phase=='primary' else retries).append((tf,lane))
                except StopIteration as done:results[tf]=done.value
            work=pending
        for tf,lane in retries:
            while True:
                try:next(lane)
                except StopIteration as done:
                    results[tf]=done.value
                    break
        return results

    def _partitions(self, inventory, pack, cutoff, *, defer_retries=False):
        planned_cutoff=cutoff;anchor=None
        anchor_first,self.anchor_first_response=self.anchor_first_response,False
        pack_started=self.budget.clock()
        instruments = {i.native_symbol: i for i in inventory.instruments}
        supported = tuple(n for n in inventory.symbols if n in pack.supported_symbols)
        unsupported = tuple(n for n in inventory.symbols if n not in pack.supported_symbols)
        attempts, effective, observations, requested_logically, dispatched, pending = [], [], [], [], [], []

        def execute(names, recovery=False):
            nonlocal cutoff,anchor
            metadata, data, acquired, sent = {}, None, False, False
            provider_matches = [];provider_nonmatches=[]
            try:
                if self.unavailable_reason:raise ProviderError(self.unavailable_reason)
                if self.transport_remaining is not None and self.transport_remaining()<=0:
                    raise ProviderError('REQUEST_BUDGET_EXHAUSTED',{'request_dispatched':False})
                if (self.max_pack_seconds is not None and
                        self.budget.clock()-pack_started>=self.max_pack_seconds):
                    raise ProviderError('PACK_TIME_SLICE_DEFERRED',{'request_dispatched':False})
                self.budget.acquire(recovery)
                acquired = True
                requested_logically.extend(names)
                # A request already in flight must also fit the current lane
                # and overall wall allowances, not merely start before them.
                http = getattr(getattr(self.source, 'client', None), 'http', None)
                previous_timeout = getattr(http, 'timeout', None)
                deadlines = []
                if self.max_pack_seconds is not None:
                    deadlines.append(pack_started + self.max_pack_seconds)
                remaining=self.budget.remaining_seconds()
                if remaining is not None:
                    deadlines.append(self.budget.clock()+remaining)
                try:
                    if isinstance(previous_timeout, (int, float)) and deadlines:
                        remaining = min(deadlines) - self.budget.clock()
                        if remaining <= 0:
                            raise ProviderError('SCREEN_WALL_BUDGET_EXHAUSTED', {'request_dispatched': False})
                        http.timeout = min(previous_timeout, remaining)
                    data, metadata = self.source.screen(names, pack)
                finally:
                    if isinstance(previous_timeout, (int, float)):
                        http.timeout = previous_timeout
                dispatched.extend(names);sent=True
                self.budget.record(metadata)
                candidate=cutoff
                if anchor_first and anchor is None and isinstance(data,dict):
                    # screener_run has no historical as_of query. Establish the
                    # snapshot ONCE from its first valid closed partition, after
                    # inventory/connection latency. Later partitions can never
                    # advance it. Mixed/newer partitions remain explicit gaps.
                    width=WIDTHS[pack.timeframe]
                    lower=utc(cutoff)-timedelta(seconds=width)
                    if self.minimum_anchor_cutoff:lower=max(lower,utc(self.minimum_anchor_cutoff))
                    ends=[datetime.fromtimestamp(r['observationTime']+width,timezone.utc).isoformat()
                        for r in data.get('results',[]) if isinstance(r,dict) and r.get('symbol') in names
                        and type(r.get('observationTime')) is int and r['observationTime']%width==0
                        and lower<=datetime.fromtimestamp(r['observationTime']+width,timezone.utc)
                        <=utc(metadata['received_at_utc'])]
                    if ends:candidate=max(ends,key=utc)
                receipt, values = normalize_screen(names, data, metadata, pack=pack,
                    instruments=instruments, cutoff=candidate)
                # A provider match is an output of the pass-through rules, not
                # proof that its reading or timestamp passed local validation.
                rule_ids = [rule['id'] for rule in data['rules']]
                for row in data['results']:
                    readings = row.get('values') if isinstance(row, dict) else None
                    if (row.get('symbol') in names and isinstance(readings, list)
                            and len(readings) == len(rule_ids)
                            and all(isinstance(value, dict) and value.get('ruleId') == rule_id
                                    and value.get('matched') is True
                                    for value, rule_id in zip(readings, rule_ids))):
                        provider_matches.append(row['symbol'])
                    elif (row.get('symbol') in names and isinstance(readings,list)
                          and any(isinstance(value,dict) and value.get('ruleId') in rule_ids
                                  and value.get('matched') is False for value in readings)):
                        provider_nonmatches.append(row['symbol'])
                if anchor_first and anchor is None and values:
                    cutoff=candidate
                    anchor={'policy':'FIRST_VALID_CLOSED_REMOTE_PARTITION_THEN_IMMUTABLE',
                        'planning_cutoff':planned_cutoff,'frozen_cutoff':cutoff,
                        'frozen_at':metadata['received_at_utc'],'source_response_sha256':metadata['response_sha256'],
                        'historical_asof_query_supported':False,'future_rows_accepted':False}
            except (ContractError, KeyError, TypeError, ValueError, AttributeError, IndexError) as error:
                # Use fixed internal codes only; never serialize arbitrary remote
                # error text, session IDs, keys, or raw exception messages.
                code = safe_error(error)
                if isinstance(error, ProviderError) and error.receipt:
                    metadata = error.receipt
                    if acquired and metadata.get('request_dispatched') is not False:
                        self.budget.record(metadata)
                if acquired and not sent and metadata.get('request_dispatched') is not False:
                    dispatched.extend(names);sent=True
                receipt, values = failed_receipt(names, pack, code, metadata), []
                if code in {"HTTP_403", "HTTP_451", "HTTP_418", "HTTP_429", "ROUTE_DISABLED", "REQUEST_BUDGET_EXHAUSTED"} or (
                        code=='PROVIDER_BUSY_COOLDOWN' and not self.transient_recovery):
                    self.budget.stop(code)
            counts = ({key: data[key] if type(data.get(key)) is int and data[key] >= 0 else None
                       for key in ["screened", "evaluated", "matched", "returned", "couldNotEvaluate"]}
                      if isinstance(data, dict) else None)
            row_times = {};returned_rows=[]
            if isinstance(data, dict) and isinstance(data.get("results"), list):
                for row in data["results"]:
                    if isinstance(row,dict) and isinstance(row.get('symbol'),str):
                        returned_rows.append(row['symbol'])
                    if isinstance(row, dict) and row.get("symbol") in names and type(row.get("observationTime")) is int:
                        row_times[row["symbol"]] = row["observationTime"]
            attempts.append({**calculation_report(receipt, pack, provider_counts=counts),
                'matched_symbols': provider_matches,
                'explicit_unmatched_symbols':provider_nonmatches,
                "dispatched": sent, "provider_reported_bar_open_seconds": row_times,
                "received_at_utc":metadata.get('received_at_utc'),
                "reported_returned_symbols":sorted(set(returned_rows)&set(names)),
                "duplicate_requested_symbols":sorted(n for n in set(returned_rows)&set(names)
                                                     if returned_rows.count(n)>1),
                "provider_as_of":data.get('evidence',{}).get('asOfUtc') if isinstance(data,dict) else None,
                "recovery":recovery})
            if (self.transient_recovery and not recovery and receipt.provider_error in
                    {'PROVIDER_BUSY_COOLDOWN','PROVIDER_PENDING_EMPTY_202','NETWORK_OR_TLS_FAILURE','HTTP_502','HTTP_503','HTTP_504'}
                    and self.budget.retries<self.budget.retry_limit and self.budget.capacity_for()):
                if defer_retries and receipt.provider_error!='PROVIDER_BUSY_COOLDOWN':
                    pending.append((names,receipt))
                    return
                if receipt.provider_error!='PROVIDER_BUSY_COOLDOWN':
                    resumed=True
                elif isinstance(self.source,BasisScreenSource):
                    now=self.budget.clock()
                    limits=[60]
                    if self.max_pack_seconds is not None:limits.append(pack_started+self.max_pack_seconds-now)
                    remaining=self.budget.remaining_seconds()
                    if remaining is not None:limits.append(remaining)
                    resumed=self.source.resume_after_busy(max_wait=max(0,min(limits)))
                else:
                    resumed=bool(getattr(self.source,'resume_after_busy',lambda:False)())
                attempts[-1]['bounded_resume_authorized']=resumed
                if resumed:
                    execute(names,True)
                    return
            if receipt.provider_error=='PROVIDER_BUSY_COOLDOWN':self.budget.stop('PROVIDER_BUSY_COOLDOWN')
            if self.deferred_tool_recovery and not recovery and receipt.provider_error=='MCP_TOOL_ERROR' and not self.budget.stopped_reason:
                pending.append((names,receipt))
                return
            # A partial valid partition keeps its accepted rows. Recover only
            # requested-but-absent identities once, after healthy partitions,
            # under the same frozen cutoff and physical retry budget.
            missing=tuple(n for n in names if receipt.failed_symbols.get(n)=='MISSING_ID_NO_EVALUATION_PROOF')
            if self.transient_recovery and not recovery and missing and not receipt.provider_error and not receipt.truncated:
                effective.append(replace(receipt,requested_symbols=tuple(n for n in names if n not in missing),
                    failed_symbols={n:r for n,r in receipt.failed_symbols.items() if n not in missing},
                    field_failures={k:{n:r for n,r in f.items() if n not in missing}
                                    for k,f in receipt.field_failures.items()}))
                observations.extend(values)
                pending.append((missing,replace(receipt,requested_symbols=missing,evaluated_symbols=(),
                    returned_symbols=(),recognized_symbols=(),failed_symbols={n:'MISSING_ID_NO_EVALUATION_PROOF' for n in missing},source_cutoffs={},
                    field_returned_symbols={},
                    field_failures={k:{n:r for n,r in f.items() if n in missing}
                                    for k,f in receipt.field_failures.items()})))
                return
            # Tool failure or truncation gets finite smaller partitions. A known
            # denial, sparse function or missing ID never triggers an open loop.
            retryable = receipt.truncated or receipt.provider_error == "MCP_TOOL_ERROR"
            if (retryable and len(names) > 1 and not self.budget.stopped_reason
                    and self.budget.retries + 2 <= self.budget.retry_limit
                    and self.budget.capacity_for(2)):
                if defer_retries and not recovery:
                    pending.append((names,receipt))
                    return
                split = len(names) // 2
                execute(names[:split], True)
                execute(names[split:], True)
            else:
                effective.append(receipt)
                observations.extend(values)

        for part in partitions(supported, self.partition_size):
            execute(part)
            yield 'primary',anchor
        if defer_retries:yield 'retry',None
        # Retry distinct transient-fault partitions after healthy work, rather
        # than spending both recovery credits on the first failing half-group.
        # Truncation still needs finite bisection. Never retry denials or clocks.
        for names,receipt in pending:
            if (not self.budget.stopped_reason and self.budget.retries<self.budget.retry_limit
                    and self.budget.capacity_for()):
                if defer_retries and receipt.truncated:
                    if (len(names)<=1 or self.budget.retries+2>self.budget.retry_limit
                            or not self.budget.capacity_for(2)):
                        effective.append(receipt)
                    else:
                        split=len(names)//2
                        execute(names[:split],True)
                        execute(names[split:],True)
                else:execute(names,True)
            else:effective.append(receipt)
            yield 'retry',None
        evaluated = tuple(n for r in effective for n in r.evaluated_symbols)
        failures = {n: reason for r in effective for n, reason in r.failed_symbols.items()}
        failures.update({n: "UNVERIFIED_PROVIDER_SYMBOL_SCOPE" for n in unsupported})
        if set(evaluated) | set(failures) != set(inventory.symbols) or set(evaluated) & set(failures):
            raise ContractError("EFFECTIVE_PARTITION_ACCOUNTING")
        requested=set(dispatched)
        returned={n for a in attempts for n in a['reported_returned_symbols']}
        deferred={n:failures[n] for n in failures if n not in requested and n not in unsupported}
        rejected={n:reason for n,reason in failures.items() if n in requested}
        return {
            "pack_id": pack.id, "timeframe": pack.timeframe, "cutoff_utc": cutoff,
            "snapshot_anchor":anchor,
            "formula_version": pack.version, "formula_sha256": pack.formula_hash,
            "operating_scope": "NARROW_PROVIDER_REPORTED_OBSERVATION_ONLY",
            "inventory_mode": inventory.mode, "eligible_contracts": inventory.report()["eligible_contracts"],
            "provisionally_identified_contracts": list(inventory.provisional_symbols),
            "planned_symbols": list(inventory.symbols),
            "logical_requested_symbols": list(dict.fromkeys(requested_logically)),
            "requested_symbols": list(dict.fromkeys(dispatched)),
            "dispatched_symbols": list(dict.fromkeys(dispatched)),
            "validated_symbols": list(evaluated),
            "not_requested_symbols": [n for n in inventory.symbols if n not in dispatched],
            "evaluated_symbols": list(evaluated), "failed_symbols": rejected if self.transient_recovery else failures,
            "failure_scope":"REQUESTED_ONLY" if self.transient_recovery else 'LEGACY_NOT_EVALUATED; SEE_REQUESTED_FAILURES',
            "requested_failed_symbols":rejected,
            "not_evaluated_reasons":failures,"deferred_symbols":deferred,
            "unsupported_symbols":list(unsupported),
            "selected_for_current_screen":list(supported),
            "time_accepted_symbols":list(evaluated),
            "missing_after_request":sorted(requested-returned),
            "rejected_after_cutoff":sorted(n for n,v in rejected.items() if v=='AFTER_FROZEN_CUTOFF'),
            "recognized_symbols": sorted({n for r in effective for n in r.recognized_symbols}),
            "returned_symbols":sorted(returned),
            "response_validated_symbols":sorted({n for r in effective for n in r.returned_symbols}),
            "duplicate_requested_symbols":sorted({n for a in attempts for n in a['duplicate_requested_symbols']}),
            "truncated_symbols":sorted({n for a in attempts if a['truncated'] for n in a['requested_symbols']}),
            "matched_symbols": sorted({n for a in attempts for n in a['matched_symbols']}),
            "explicit_unmatched_symbols":sorted({n for a in attempts for n in a['explicit_unmatched_symbols']}),
            "missing_symbols": sorted(requested-returned),
            "provider_added_fillers": sorted({n for a in attempts for n in a["filler_symbols"]}),
            "truncated_attempts": sum(a["truncated"] for a in attempts),
            "source_cutoffs": {n: t for r in effective for n, t in r.source_cutoffs.items()},
            "valid_remote_core_evaluated": 0, "qualified_method_predicates_evaluated": 0,
            "calculation": pack.column_id, "calculation_coverage": [calculation_report(r, pack) for r in effective],
            "attempts": attempts, "observations": observations,
            "zero_opportunities_established": False,
            "recovery_policy":"DEFER_DISTINCT_TOOL_FAULTS_AND_ABSENT_ROWS; BISECT_TRUNCATION" if self.deferred_tool_recovery else "BOUNDED_BISECTION",
        }


def safe_error(error):
    # Contract errors are all internal symbolic codes. Do not trust even an
    # exception's text unless it is one of those fixed codes.
    code = str(error)
    allowed = {
        'REVALIDATION_CLOCK_REGRESSION', 'REVALIDATION_CUTOFF_CHANGED_DURING_FETCH',
        'OBSTACLE_IDENTITY_MISMATCH', 'BASIS_WORKLOAD_NOT_AUTHORIZED', 'BASIS_HTTP_ALLOWANCE_INVALID',
        'BASIS_FORMULA_UNAVAILABLE', 'FORMULA_ARGUMENTS_REQUIRED', 'FORMULA_SCOPE_REQUIRED',
        'FORMULA_CURRENT_CUTOFF_REQUIRED', 'FORMULA_SCOPE_MISMATCH', 'FORMULA_CUTOFF_MISMATCH',
        'FORMULA_HISTORY_UNATTESTED', 'FORMULA_VALUE_UNAVAILABLE', 'FORMULA_RESULT_MISMATCH',
        'BASIS_AUTH_CONFIGURATION_UNAVAILABLE', 'BASIS_AUTH_CONFIGURATION_INVALID', 'BASIS_SECRET_IN_RESPONSE',
        'PRODUCTION_SPECIALIST_SCOPE', 'LIVE_SPECIALIST_SCOPE_REQUIRES_LIVE_MODE',
        'BINANCE_WEIGHT_LIMIT_UNVERIFIED', 'BINANCE_WEIGHT_DEFERRED', 'BINANCE_ENDPOINT_WEIGHT_EXCEEDS_LIMIT',
        'QUALIFIED_POINT_UNAVAILABLE', 'OFFICIAL_POINT_UNAVAILABLE',
        'EXECUTED_FLOW_WINDOW_INCOMPLETE', 'EXECUTED_FLOW_SEQUENCE_GAP',
        'SCREEN_WALL_BUDGET_EXHAUSTED','RUN_ABSOLUTE_RUNTIME_LIMIT',
        'PACK_TIME_SLICE_DEFERRED',
        'PROVIDER_PENDING_EMPTY_202',
        'PROVIDER_BUSY_COOLDOWN',
        'CLOSED_HISTORY_REQUIRED','CLOSED_BAR_CUTOFF_MISMATCH','ORACLE_FORMULA_NOT_IMPLEMENTED',
        'OFFLINE_SOURCE_UNAVAILABLE','OFFLINE_REPLAY_SCOPE','SOURCE_QUALIFICATION_CONTRACT',
        'HISTORICAL_EVIDENCE_UNAVAILABLE','QUERY_RESPONSE_SCOPE_OR_FRESHNESS',
        'SAVED_REVIEW_ARCHIVE_INVALID', 'SAVED_REVIEW_OUTPUT_REQUIRED',
        'DIAGNOSTIC_EXPORT_COLLISION', 'DIAGNOSTIC_ARCHIVE_INVALID',
        'OFFLINE_INPUT_EMPTY', 'OFFLINE_ARCHIVE_INPUT', 'OFFLINE_ARCHIVE_DUPLICATE_SAMPLE',
        'OFFLINE_ARCHIVE_SOURCE_HASH', 'OFFLINE_ARCHIVE_INTEGRITY', 'OFFLINE_ARCHIVE_VERSION',
        'OFFLINE_ARCHIVE_OUTPUT_MISMATCH', 'OFFLINE_ARCHIVE_PRIVATE_CONTENT', 'OFFLINE_ARCHIVE_SIZE',
        'LIVE_SOURCE_QUALIFICATION_REQUIRED','RESOURCE_PLAN_CONTRACT','NO_SAVED_RESEARCH_REPORT',
        'LOCAL_ONLY_ANALYTICAL_PROBE','EXACT_ELIGIBLE_CONTRACT_REQUIRED',
        'CUTOFF_AFTER_EVALUATION','SOURCE_NOT_AVAILABLE_AT_EVALUATION',
        'MEASUREMENT_UNIT_MISMATCH','INVALID_RETURNED_HISTORY','MEASUREMENT_UNAVAILABLE',
        'SCREEN_HISTORY_SCOPE_MISMATCH','SCREEN_INSTRUMENT_MISMATCH',
        'ZERO_OR_UNDEFINED_REFERENCE_ATR','BALANCE_BASELINE_WINDOW',
        'TAPE_SCOPE_OR_PROVENANCE','EXECUTED_TAPE_SEQUENCE_REQUIRED','TRADE_TICK_ALIGNMENT',
        'STRICT_TAPE_SCHEMA_REQUIRED','SOURCE_CAPABILITY_REQUIRED_COMPLETE_EXECUTED_TAPE',
        'PROFILE_BIN_OR_UNITS','NO_EXECUTED_TRADES_IN_WINDOW','BOUNDED_PROFILE_BIN_COUNT_REQUIRED',
        'SPECIALIST_ENVELOPE_SCOPE_OR_TIME','STRICT_SPECIALIST_ENVELOPE_SCHEMA',
        'TRUE_COMPLETE_PROFILE_REQUIRED','NAKED_POC_CONTIGUOUS_HISTORY_REQUIRED',
        'FOOTPRINT_TRIAL_PARAMETERS','COMPARABLE_REPEATED_ATTEMPTS_REQUIRED',
        'AGGRESSION_REFERENCE_BOUNDS','ATTEMPT_SCOPE_OR_ORDER','ATTEMPTS_DURATION_MISMATCH',
        'LIQUIDATION_COVERAGE_REQUIRED','FORCED_ORDER_IDENTITY_OR_WINDOW',
        'RESIDUAL_BASELINE_REQUIRED','OI_IDENTITY_UNITS_OR_MARK_ALIGNMENT',
        'FUNDING_KIND_OR_UNITS','FUNDING_ACTUAL_INTERVAL_REQUIRED','BASIS_CLOCK_ALIGNMENT',
        'CATALYST_SOURCE_OR_TIMES','UNKNOWN_METHODOLOGY','INDEPENDENT_CONFIRMED_IMPULSE_REQUIRED',
        'ZERO_IMPULSE','PRESELECTED_COMPLETED_CRT_REFERENCE_REQUIRED','PREDECLARED_SESSION_REQUIRED',
        'INCOMPLETE_SESSION_BALANCE','PRIMARY_TIMING_SOURCE_REQUIRED','TIMING_WINDOW',
        'PROFILE_MIGRATION_SCOPE_MISMATCH','DEPTH_IDENTITY_UNITS','STALE_DEPTH',
        'ORDERED_DEPTH_REQUIRED','SPECIALIST_METHOD_ADAPTER_REQUIRED','UNQUALIFIED_ANALYTICAL_ROUTE_A',
        'REGISTERED_DSL_NODE_REQUIRED','DSL_FIELD','DSL_POSITIVE_LAG','DSL_BOUNDED_WINDOW',
        'UNREGISTERED_DSL_OPERATION','DUPLICATE_PACK_COLUMN','PACK_DEPENDENCY_CYCLE',
        'PACK_DEPENDENCY_MISSING','SOURCE_CAPABILITY_REQUIRED','BUDGET_SCENARIO',
        'SESSION5_CAPABILITY_BOUNDARY','SOURCE_PRICE_MISMATCH','RESEARCH_DB_CORRUPT',
        'RESEARCH_DB_CORRUPT_OR_BUSY','RESEARCH_DB_VERSION_UNSUPPORTED','NOT_A_RESEARCH_DATABASE',
        'RESEARCH_WRITER_BUSY','RESEARCH_SNAPSHOT_CORRUPT','RESEARCH_CUTOFF_REGRESSION',
        'HISTORY_BEFORE_CURRENT_CONTRACT_LISTING','CONTRACT_IDENTITY_CHANGED',
        'TARGETED_BOUNDED_REF_REQUIRED',
        'FACT_PROVENANCE', 'BENCHMARK_HISTORY_REQUIRED', 'AMBIGUOUS_CONTEXT_SOURCE',
        'CONTEXT_STRUCTURE_SCHEMA', 'STRUCTURE_CARD_CONTRACT', 'NULL_AND_OPPOSING_RIVAL_REQUIRED',
        'CONFLICTING_STRUCTURE_DUPLICATE', 'AMBIGUOUS_RESEARCH_FACT', 'EVENT_NOT_AVAILABLE',
        'QUERY_CONTRACT', 'QUERY_BUDGET', 'QUERY_RESPONSE_SCOPE_OR_FRESHNESS',
        'MAX_SHORTLIST_FIVE', 'SPECIALIST_SCOPE_MISMATCH', 'SESSION4_CAPABILITY_BOUNDARY',
        'ANCHOR_NOT_PREDECLARED_OR_INCOMPLETE', 'BAR_AVAILABILITY_ORDER', 'BAR_PROVENANCE_OR_FORMING',
        'BOUNDED_CLOSED_SAMPLE_REQUIRED', 'BOUNDED_HISTORY_REQUIRED', 'DIRECTION_REQUIRED',
        'DUPLICATE_INVENTORY_SOURCE', 'DUPLICATE_INVENTORY_SYMBOL', 'DUPLICATE_JSON_KEY',
        'DUPLICATE_MARKET_ROW', 'DUPLICATE_OR_INVALID_FILTER', 'EVENT_CAUSAL_TIME',
        'EVENT_SOURCE_REQUIRED', 'EXCHANGE_INFO_SCHEMA', 'EXCHANGE_INSTRUMENT_SCHEMA',
        'FUTURE_BAR', 'HTTP_400', 'HTTP_418',
        'HYPOTHESIS_REFERENCE', 'HYPOTHESIS_UNKNOWN_EVIDENCE', 'IMMUTABLE_LEDGER_CONFLICT',
        'INCOMPLETE_TAIL_LIQUIDITY_DENOMINATOR', 'INCOMPLETE_UNIVERSE_CANNOT_BE_VERIFIED', 'INSTRUMENT_FILTER_SCHEMA',
        'INSUFFICIENT_HISTORY', 'INSUFFICIENT_INDEPENDENT_TAIL_MEMBERS', 'INVALID_TAKER_OR_VOLUME',
        'INVALID_VOLUME_UNITS', 'INVENTORY_FRESHNESS_POLICY', 'INVENTORY_FUTURE_CAPTURE',
        'INVENTORY_JSON_INVALID', 'INVENTORY_MEMBERSHIP', 'INVENTORY_MODE',
        'INVENTORY_NOT_KNOWN_AT_SCAN', 'INVENTORY_PROVENANCE_REQUIRED', 'INVENTORY_ROW_LIMIT',
        'INVENTORY_SIZE_LIMIT', 'INVENTORY_SOURCE_NOT_REGISTERED', 'KLINES_REQUIRE_VERIFIED_IDENTITY',
        'KLINE_CLOSE_SEMANTICS', 'KLINE_SCHEMA_OR_COUNT', 'LEDGER_MUST_BE_UNDER_WORK',
        'LEDGER_NONCHRONOLOGICAL_EVENT', 'LIFECYCLE_TIME_REGRESSION', 'LISTING_TIME_INVALID',
        'LIVE_INVENTORY_PARTIAL', 'MISSING_OR_MISALIGNED_BARS', 'NEGATIVE_VOLUME',
        'NONSTANDARD_JSON_NUMBER', 'OHLC_INCONSISTENT', 'ORACLE_FORMULA_NOT_IMPLEMENTED',
        'ORACLE_FORMULA_WINDOW_CHANGED', 'ORACLE_INCOMPLETE_INDEPENDENT_WINDOW', 'ORACLE_INSUFFICIENT_WARMUP',
        'ORACLE_SOURCE_CUTOFF_MISMATCH', 'ORACLE_SOURCE_IDENTITY', 'ORACLE_TAIL_CLOCK',
        'ORACLE_UNALIGNED_TAIL', 'PERCENTILE_BASELINE_LENGTH', 'PROVISIONAL_SYMBOL_SET',
        'QUANTITY_RANGE', 'RECORDED_BINANCE_ACCESS_DENIAL', 'REFERENCE_BAR_IDENTITY',
        'REFERENCE_BOUNDS', 'REFERENCE_CAUSAL_TIME', 'REFERENCE_IDENTITY_OR_BOUNDS',
        'REFERENCE_LIFECYCLE_STATE', 'REFERENCE_NOT_AVAILABLE', 'RELATIVE_ALIGNMENT',
        'SELECTED_SAMPLE_BUDGET_EXHAUSTED', 'STALE_OR_INCOMPLETE_BAR_TAIL', 'STALE_TAIL_INVENTORY',
        'STALE_TAIL_LIQUIDITY', 'SWING_TRIAL_WIDTH', 'TAIL_LIQUIDITY_SOURCE',
        'TAIL_REQUIRES_VERIFIED_INVENTORY_AND_LIQUIDITY', 'TIMEFRAME_UNSUPPORTED',
    } | {
        "HTTP_403", "HTTP_451", "HTTP_429", "HTTP_500", "HTTP_502", "HTTP_503", "HTTP_504",
        "ROUTE_DISABLED", "REQUEST_BUDGET_EXHAUSTED", "RESPONSE_BYTE_BUDGET_EXHAUSTED",
        "NETWORK_OR_TLS_FAILURE", "RESPONSE_SIZE_LIMIT", "MCP_TOOL_ERROR", "MCP_RPC_ERROR",
        "MALFORMED_JSON", "MCP_ENVELOPE_MISMATCH", "MCP_TOOLS_SCHEMA", "READ_ONLY_ANNOTATION_CHANGED",
        "SCREEN_SCHEMA", "SCREEN_COUNT_SCHEMA", "SCREEN_COUNTS_INCONSISTENT", "DUPLICATE_PROVIDER_ROW",
        "SCREEN_SCOPE_MISMATCH", "RETURNED_FORMULA_MISMATCH", "SCREEN_HIDDEN_TRUNCATION_OR_COUNTS",
        "FINITE_EXPORT_DROPPED_EVALUATED_ROWS", "UNREGISTERED_FORMULA", "TOOL_ARGUMENT_SCHEMA",
        "RESEARCH_TOOL_NOT_ALLOWED", "MCP_PROTOCOL_OR_CAPABILITY", "MCP_DATA_OBJECT_REQUIRED",
        "INVENTORY_PROVENANCE_REQUIRED", "INVENTORY_FRESHNESS_POLICY", "INVENTORY_FUTURE_CAPTURE",
        "INVENTORY_NOT_KNOWN_AT_SCAN", "INVENTORY_JSON_INVALID", "INVENTORY_SIZE_LIMIT",
        "DUPLICATE_JSON_KEY", "NONSTANDARD_JSON_NUMBER", "EXCHANGE_INFO_SCHEMA",
        "EXCHANGE_INSTRUMENT_SCHEMA", "DUPLICATE_INVENTORY_SYMBOL", "INVALID_UTC", "UTC_OFFSET_REQUIRED",
        "INSTRUMENT_FILTER_SCHEMA", "DUPLICATE_OR_INVALID_FILTER", "QUANTITY_RANGE", "LISTING_TIME_INVALID",
        "NONFINITE_OR_NONPOSITIVE_NUMBER", "INVALID_NUMBER", "BOOLEAN_IS_NOT_NUMBER",
        "EXACT_NATIVE_SYMBOL_REQUIRED", "OUTPUT_MUST_BE_NEW_JSON_UNDER_WORK", "IMMUTABLE_REFERENCE_DRIFT",
    }
    return code if isinstance(error, ContractError) and code in allowed else "PROVIDER_OR_CONTRACT_FAILURE"


def failure_diagnostic(error, category, phase, **operation):
    """Capture code-owned metadata without exception messages or frame locals."""
    from pathlib import Path
    import re

    name = type(error).__name__
    diagnostic = {'category': category, 'processing_stage': phase, **operation,
                  'exception_type': name if re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,63}', name) else 'Exception'}
    if isinstance(error, ContractError):
        code = safe_error(error)
        if code != 'PROVIDER_OR_CONTRACT_FAILURE':
            diagnostic['contract_code'] = code
        elif re.fullmatch(r'(?:RESEARCH|RUNNER|FILE|EXTERNAL_CONTEXT)_[A-Z0-9_]{1,88}', str(error)):
            # Ordinary runner and research contract reasons are symbolic.
            diagnostic['contract_code'] = str(error)
    from .research import EvidenceConflict
    if isinstance(error, EvidenceConflict):
        diagnostic['conflict'] = error.diagnostic
    project = Path(__file__).resolve().parent
    frame = error.__traceback__
    while frame is not None:
        location = Path(frame.tb_frame.f_code.co_filename)
        if location.is_absolute() and location.is_relative_to(project):
            diagnostic['location'] = f'researcher/{location.relative_to(project).as_posix()}:{frame.tb_lineno}'
            diagnostic['function'] = frame.tb_frame.f_code.co_name
        frame = frame.tb_next
    return diagnostic


def coherent_observations(observations, *, timeframe, cutoff):
    """Explicit join guard for later consumers; no cross-timeframe time coercion."""
    selected = list(observations)
    if any(o["timeframe"] != timeframe or utc(o["window_end_utc"]) != utc(cutoff)
           or o["temporal_status"] != "CLOSED_CURRENT" for o in selected):
        raise ContractError("INCOHERENT_TEMPORAL_JOIN")
    return selected
