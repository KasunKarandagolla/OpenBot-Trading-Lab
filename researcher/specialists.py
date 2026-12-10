"""Strict executed-data adapters and deterministic specialist reducers.

No network or implicit OHLC conversion. These algorithms do not establish a
provider's entitlement, tape completeness, or Binance production capability.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal as D, ROUND_FLOOR
from .contracts import ContractError, Instrument, number, symbol, utc, digest, encode

VERSION = 'executed-specialists-6a.1'


@dataclass(frozen=True)
class SpecialistEnvelope:
    native_symbol: str
    venue: str
    contract_type: str
    units: str
    start: str
    end: str
    known_at: str
    available_at: str
    received_at: str
    source_hash: str
    coverage: str
    mode: str
    payload: dict

    def __post_init__(self):
        symbol(self.native_symbol)
        if (self.venue!='BINANCE_USDM' or self.contract_type!='LINEAR_USDT_PERPETUAL'
                or not self.units or not self.source_hash or not isinstance(self.payload,dict)
                or self.coverage not in {'COMPLETE','PARTIAL','SAMPLED','MODELED'}
                or self.mode not in {'LIVE','AUTHENTIC_REPLAY','SYNTHETIC'}
                or not utc(self.start)<utc(self.end)<=utc(self.known_at)<=utc(self.available_at)<=utc(self.received_at)):
            raise ContractError('SPECIALIST_ENVELOPE_SCOPE_OR_TIME')
        aggregate=self.payload.get('tape')
        if isinstance(aggregate,AggregateBinWindow) and (
                aggregate.native_symbol!=self.native_symbol or aggregate.venue!=self.venue
                or aggregate.contract_type!=self.contract_type or aggregate.mode!=self.mode
                or aggregate.source_hash!=self.source_hash or aggregate.coverage!=self.coverage
                or utc(aggregate.start)!=utc(self.start) or utc(aggregate.end)!=utc(self.end)
                or utc(aggregate.available_at)!=utc(self.available_at)
                or utc(aggregate.received_at)!=utc(self.received_at)):
            raise ContractError('SPECIALIST_ENVELOPE_SCOPE_OR_TIME')


def adapt_specialist(raw):
    if not isinstance(raw,dict) or set(raw)!=set(SpecialistEnvelope.__dataclass_fields__):
        raise ContractError('STRICT_SPECIALIST_ENVELOPE_SCHEMA')
    return SpecialistEnvelope(**raw)


@dataclass(frozen=True)
class Trade:
    id: str
    at: str
    price: D
    base: D
    aggressor: str

    def __post_init__(self):
        object.__setattr__(self,'price',number(self.price,positive=True))
        object.__setattr__(self,'base',number(self.base,positive=True))


@dataclass(frozen=True)
class TapeWindow:
    native_symbol: str
    venue: str
    contract_type: str
    start: str
    end: str
    available_at: str
    received_at: str
    source_hash: str
    coverage: str
    tick: D
    trades: tuple[Trade, ...]
    mode: str
    units: str = 'BASE_ASSET'

    def __post_init__(self):
        symbol(self.native_symbol)
        if (not self.venue or self.contract_type != 'LINEAR_USDT_PERPETUAL' or not self.source_hash
                or self.units != 'BASE_ASSET' or self.coverage not in {'COMPLETE','PARTIAL','SAMPLED'}
                or self.mode not in {'SYNTHETIC','AUTHENTIC_REPLAY','LIVE'}
                or not utc(self.start) < utc(self.end) <= utc(self.available_at) <= utc(self.received_at)):
            raise ContractError('TAPE_SCOPE_OR_PROVENANCE')
        tick = number(self.tick, positive=True)
        object.__setattr__(self,'tick',tick)
        ids = set(); prior = utc(self.start)
        for t in self.trades:
            if (not isinstance(t, Trade) or not t.id or t.id in ids or t.aggressor not in {'BUY','SELL'}
                    or not prior <= utc(t.at) < utc(self.end)):
                raise ContractError('EXECUTED_TAPE_SEQUENCE_REQUIRED')
            p = number(t.price, positive=True); number(t.base, positive=True)
            if p % tick:
                raise ContractError('TRADE_TICK_ALIGNMENT')
            prior = utc(t.at); ids.add(t.id)

    def require_complete(self):
        if self.coverage != 'COMPLETE':
            raise ContractError('SOURCE_CAPABILITY_REQUIRED_COMPLETE_EXECUTED_TAPE')

    @property
    def id(self):
        identity={k:v for k,v in self.__dict__.items()
            if k not in {'received_at','available_at','source_hash','mode'}}
        return digest(encode(identity).encode())


def adapt_tape(raw):
    """Strict schema. An OHLC row, composite or missing coverage cannot pass."""
    fields = set(TapeWindow.__dataclass_fields__)
    if not isinstance(raw, dict) or set(raw) != fields:
        raise ContractError('STRICT_TAPE_SCHEMA_REQUIRED')
    data = dict(raw)
    data['trades'] = tuple(Trade(**r) for r in data['trades'])
    return TapeWindow(**data)


def price_bins(tape, *, width, origin=D(0), units='BASE_ASSET'):
    tape.require_complete()
    width = number(width, positive=True); origin = number(origin)
    if width % tape.tick or origin % tape.tick or units not in {'BASE_ASSET','USDT_QUOTE'}:
        raise ContractError('PROFILE_BIN_OR_UNITS')
    volumes = {}
    for t in tape.trades:
        k = int(((t.price-origin)/width).to_integral_value(rounding=ROUND_FLOOR))
        v = t.base if units == 'BASE_ASSET' else t.base*t.price
        row = volumes.setdefault(k, {'BUY':D(0), 'SELL':D(0)})
        row[t.aggressor] += v
    if not volumes:
        raise ContractError('NO_EXECUTED_TRADES_IN_WINDOW')
    if max(volumes)-min(volumes) > 10000:
        raise ContractError('BOUNDED_PROFILE_BIN_COUNT_REQUIRED')
    return {k: volumes.get(k, {'BUY':D(0),'SELL':D(0)}) for k in range(min(volumes), max(volumes)+1)}


def trade_value(tape):
    """Actual executed first and second moments, distinct from bar residuals."""
    tape.require_complete()
    volume=sum((t.base for t in tape.trades),D(0))
    if not volume:return {'status':'SOURCE_UNKNOWN','reason':'ZERO_EXECUTED_VOLUME'}
    mean=sum((t.price*t.base for t in tape.trades),D(0))/volume
    # Centered sum avoids a small negative caused by cancellation of E[p²]-E[p]².
    variance=sum(((t.price-mean)**2*t.base for t in tape.trades),D(0))/volume
    return {'status':'COMPUTED','vwap_executed':mean,'trade_weighted_variance':variance,
        'trade_weighted_sigma':variance.sqrt(),'tape_id':tape.id,
        'units':'PRICE_USDT_PER_BASE; VARIANCE_PRICE_SQUARED','coverage':tape.coverage}


def trade_delta(tape):
    tape.require_complete();cvd_base=cvd_quote=D(0);path=[]
    for t in tape.trades:
        side=1 if t.aggressor=='BUY' else -1
        cvd_base+=side*t.base;cvd_quote+=side*t.base*t.price
        path.append({'trade_id':t.id,'at':t.at,'cvd_base':cvd_base,'cvd_quote':cvd_quote})
    return {'anchor':tape.start,'delta_base':cvd_base,'delta_quote':cvd_quote,
        'path':path,'scope':'EXACT_EXECUTED_TAPE_NOT_BAR_DELTA','tape_id':tape.id}


def true_profile(tape, *, width, origin=D(0), units='BASE_ASSET'):
    bins = price_bins(tape, width=width, origin=origin, units=units)
    v = {k:r['BUY']+r['SELL'] for k,r in bins.items()}; total = sum(v.values(),D(0))
    poc = min(v, key=lambda k:(-v[k],k)); lo = hi = poc; covered = v[poc]
    while covered < D('.7')*total:
        left, right = v.get(lo-1), v.get(hi+1)
        if left is not None and (right is None or left >= right):
            lo -= 1; covered += v[lo]
        else:
            hi += 1; covered += v[hi]
    width, origin = number(width), number(origin)
    definition = {'version':VERSION,'venue':tape.venue,'native_symbol':tape.native_symbol,
        'window_start':tape.start,'window_end':tape.end,'known_at':tape.end,
        'available_at':tape.available_at,'received_at':tape.received_at,
        'bin_origin':origin,'bin_width':width,'units':units,'coverage':tape.coverage,
        'source_hash':tape.source_hash,'mode':tape.mode,
        'va_algorithm':'CONTIGUOUS_70_PERCENT_GREEDY_ADJACENT_TIE_LOWER; POC_TIE_LOWER'}
    identity={k:v for k,v in definition.items() if k not in {'received_at','available_at','source_hash','mode'}}
    identity['tape_id']=tape.id
    return {**definition,'id':digest(encode(identity).encode()),'tape_id':tape.id,'poc_bin':poc,
        'poc_interval':(origin+poc*width,origin+(poc+1)*width),
        'val':origin+lo*width,'vah':origin+(hi+1)*width,'value_volume':covered,
        'total_volume':total,'bins':v,'true_profile':True,'production_supported':False}


def profile_nodes(profile, *, separation=3):
    if not profile.get('true_profile') or profile['coverage'] != 'COMPLETE' or separation < 3:
        raise ContractError('TRUE_COMPLETE_PROFILE_REQUIRED')
    v = profile['bins']; keys = sorted(v)
    smooth = {k:(v[k-1]+v[k]+v[k+1])/3 for k in keys[1:-1]}
    result = []
    for kind, sign in [('HVN',1),('LVN',-1)]:
        candidates = [k for k in smooth if k-1 in smooth and k+1 in smooth
            and sign*smooth[k] > sign*smooth[k-1] and sign*smooth[k] >= sign*smooth[k+1]]
        selected = []
        for k in sorted(candidates,key=lambda k:(-sign*smooth[k],k)):
            if all(abs(k-j) >= separation for j in selected):selected.append(k)
        for k in sorted(selected):
            result.append({'id':digest(encode([profile['id'],kind,k,'MEAN3',separation]).encode()),
                'kind':kind,'bin':k,'profile_id':profile['id'],'smoothing':'MEAN3_NO_EDGE_PADDING',
                'minimum_separation':separation,'known_at':profile['known_at'],'available_at':profile['available_at']})
    return result


def first_profile_revisit(profile, later):
    later.require_complete()
    if (not profile.get('true_profile') or profile.get('coverage') != 'COMPLETE'
            or later.native_symbol != profile['native_symbol'] or later.venue != profile['venue']
            or later.mode != profile['mode'] or utc(later.start) != utc(profile['window_end'])):
        raise ContractError('NAKED_POC_CONTIGUOUS_HISTORY_REQUIRED')
    lo, hi = profile['poc_interval']
    hit = next((t for t in later.trades if lo <= t.price < hi), None)
    available=utc(profile['available_at'])
    preknown_hit=hit is not None and available<=utc(hit.at)
    status=('FIRST_REVISIT' if preknown_hit else 'HISTORICAL_FIRST_REVISIT_BEFORE_PROFILE_AVAILABLE') if hit else (
        'NAKED_THROUGH_COMPLETE_WINDOW' if available<=utc(later.end) else 'HISTORICAL_NO_REVISIT_BEFORE_PROFILE_AVAILABLE')
    return {'profile_id':profile['id'],'status':status,'profile_available_before_revisit':preknown_hit if hit else None,
            'first_trade_id':hit.id if hit else None,'known_at':hit.at if hit else later.end,
            'available_at': max(profile['available_at'], later.available_at, key=utc),
            'received_at': max(profile['received_at'], later.received_at, key=utc),
            'later_tape_id': later.id, 'later_source_hash': later.source_hash}


def profile_analysis(profile,*,later=None,separation=3):
    return {'nodes':profile_nodes(profile,separation=separation),
        'naked_poc':first_profile_revisit(profile,later) if later is not None else
            {'status':'SOURCE_CAPABILITY_REQUIRED','reason':'CONTIGUOUS_LATER_EXECUTED_HISTORY'}}


@dataclass(frozen=True)
class AggregateBinWindow:
    """Price-level totals, not a sequence of individual executions."""
    native_symbol: str
    venue: str
    contract_type: str
    start: str
    end: str
    available_at: str
    received_at: str
    source_hash: str
    coverage: str
    mode: str
    width: D
    origin: D
    bins: tuple
    timeframe: str
    provider_bucket_size: D
    coverage_from: str
    coverage_to: str
    price_convention: str = 'CENTER_GRID_CALLER_DECLARED'
    rounding: str = 'UNKNOWN'
    source_operation: str = 'orderflow_read'

    def __post_init__(self):
        symbol(self.native_symbol)
        if (self.venue!='BINANCE_USDM' or self.contract_type!='LINEAR_USDT_PERPETUAL'
                or self.coverage!='COMPLETE' or not self.source_hash
                or self.mode not in {'AUTHENTIC_REPLAY','SYNTHETIC','LIVE'}
                or self.price_convention!='CENTER_GRID_CALLER_DECLARED'
                or self.rounding!='UNKNOWN' or self.source_operation!='orderflow_read'
                or self.timeframe not in {'1m','5m','15m','1h'}
                or not utc(self.start)<utc(self.end)<=utc(self.available_at)<=utc(self.received_at)
                or not utc(self.start)<=utc(self.coverage_from)<=utc(self.coverage_to)<=utc(self.end)
                or number(self.provider_bucket_size,positive=True)!=number(self.width,positive=True)
                or number(self.width,positive=True)<=0 or not isinstance(self.bins,dict)
                or not self.bins or len(self.bins)>10001 or any(type(k) is not int for k in self.bins)
                or max(self.bins)-min(self.bins)>10000
                or sorted(self.bins)!=list(range(min(self.bins),max(self.bins)+1))):
            raise ContractError('AGGREGATE_BIN_SCOPE_OR_TIME')
        number(self.origin)
        width_seconds={'1m':60,'5m':300,'15m':900,'1h':3600}[self.timeframe]
        if ((utc(self.end)-utc(self.start)).total_seconds()!=width_seconds
                or utc(self.start).timestamp()%width_seconds!=0):
            raise ContractError('AGGREGATE_FLOW_WINDOW')
        for row in self.bins.values():
            if (not isinstance(row,dict) or set(row)!={'BUY','SELL'}
                    or number(row['BUY'])<0 or number(row['SELL'])<0):
                raise ContractError('AGGREGATE_BIN_SCHEMA')
        # A frozen dataclass alone does not freeze its nested dictionaries.
        # Copy values into immutable tuples so source-backed evidence cannot be
        # changed after it has been checked or shared with another consumer.
        object.__setattr__(self,'bins',tuple((k,number(v['BUY']),number(v['SELL']))
            for k,v in sorted(self.bins.items())))
        object.__setattr__(self,'width',number(self.width,positive=True))
        object.__setattr__(self,'origin',number(self.origin))
        object.__setattr__(self,'provider_bucket_size',number(self.provider_bucket_size,positive=True))

    @property
    def id(self):
        return digest(encode({'source_hash':self.source_hash,'symbol':self.native_symbol,
            'start':self.start,'end':self.end,'width':self.width,'origin':self.origin,
            'price_convention':self.price_convention,'rounding':self.rounding,'timeframe':self.timeframe,
            'coverage_from':self.coverage_from,'coverage_to':self.coverage_to,
            'bins':self.bins}).encode())


def basis_aggregate_bins(data, *, instrument, timeframe, start, end, received_at, source_hash,
                         width, origin, mode='AUTHENTIC_REPLAY'):
    """Convert a scoped Basis response only under a separately qualified bin grid.

    Width and origin are supplied by the caller: Basis bucketSize alone does not
    establish the displayed center spacing or its rounding convention.
    """
    if (not isinstance(instrument,Instrument) or instrument.identity_status!='EXCHANGE_VERIFIED'
            or utc(instrument.captured_at_utc)>utc(received_at)):
        raise ContractError('AGGREGATE_FLOW_INSTRUMENT_UNVERIFIED')
    native_symbol=instrument.native_symbol
    width,origin=number(width,positive=True),number(origin)
    if (not isinstance(data,dict) or data.get('symbol')!=native_symbol
            or data.get('exchange')!='binance' or data.get('market')!='futures'
            or data.get('evidenceType')!='executed_trades'
            or not isinstance(data.get('units'),dict) or data['units'].get('volume')!='base asset'
            or not source_hash or mode not in {'AUTHENTIC_REPLAY','SYNTHETIC','LIVE'}
            or not utc(start)<utc(end)<=utc(received_at)):
        raise ContractError('AGGREGATE_FLOW_SCOPE_OR_TIME')
    widths={'1m':60,'5m':300,'15m':900,'1h':3600}
    seconds=widths.get(timeframe)
    candle=data.get('candle',{})
    if (not isinstance(candle,dict) or candle.get('complete') is not True
            or seconds is None or candle.get('timeframe')!=timeframe
            or utc(candle.get('open'))!=utc(start) or utc(candle.get('close'))!=utc(end)
            or (utc(end)-utc(start)).total_seconds()!=seconds
            or utc(start).timestamp()%seconds!=0
            or not utc(start)<=utc(data.get('from'))<=utc(data.get('to'))<=utc(end)):
        raise ContractError('AGGREGATE_FLOW_WINDOW')
    rows=data.get('footprint');shown=data.get('levelsShown');total=data.get('levelsTotal')
    if (data.get('dataAvailable') is not True or data.get('coverageComplete') is not True
            or data.get('capped') is not False or not isinstance(rows,list)
            or type(shown) is not int or type(total) is not int
            or shown!=total or shown!=len(rows) or not rows or total>10001):
        raise ContractError('AGGREGATE_BINS_INCOMPLETE')
    # A caller cannot substitute a coarser apparent spacing for the provider's
    # declared bucket: absent intervening levels are not necessarily zero.
    bucket=number(data.get('bucketSize'),positive=True)
    if bucket!=width:
        raise ContractError('AGGREGATE_BIN_WIDTH_MISMATCH')
    bins={}
    for row in rows:
        if not isinstance(row,dict):raise ContractError('AGGREGATE_BIN_SCHEMA')
        price=number(row.get('price'),positive=True)
        position=(price-origin)/width
        index=int(position.to_integral_value())
        # Provider JSON can contain binary-float display artifacts.
        if abs(position-index)>D('0.000001') or index in bins:
            raise ContractError('AGGREGATE_BIN_GRID')
        buy,sell=number(row.get('buy')),number(row.get('sell'))
        if buy<0 or sell<0 or abs(number(row.get('delta'))-(buy-sell))>D('0.000001'):
            raise ContractError('AGGREGATE_BIN_ARITHMETIC')
        bins[index]={'BUY':buy,'SELL':sell}
    if max(bins)-min(bins)>10000 or sorted(bins)!=list(range(min(bins),max(bins)+1)):
        raise ContractError('AGGREGATE_BIN_ADJACENCY_UNKNOWN')
    buy=sum((v['BUY'] for v in bins.values()),D(0))
    sell=sum((v['SELL'] for v in bins.values()),D(0))
    if (abs(buy-number(data.get('buyVolume')))>D('0.000001')
            or abs(sell-number(data.get('sellVolume')))>D('0.000001')
            or abs(buy-sell-number(data.get('delta')))>D('0.000001')):
        raise ContractError('AGGREGATE_FLOW_TOTAL_MISMATCH')
    return AggregateBinWindow(native_symbol,'BINANCE_USDM','LINEAR_USDT_PERPETUAL',start,end,
        received_at,received_at,source_hash,'COMPLETE',mode,width,origin,dict(sorted(bins.items())),timeframe,bucket,
        data['from'],data['to'])


def footprint(tape, *, width, origin=D(0), ratio=D(3), minimum=D(1), stack=3):
    if isinstance(tape,AggregateBinWindow):
        if number(width)!=tape.width or number(origin)!=tape.origin or tape.coverage!='COMPLETE':
            raise ContractError('AGGREGATE_BIN_GRID')
        bins={k:{'BUY':buy,'SELL':sell} for k,buy,sell in tape.bins}
    else:
        bins = price_bins(tape,width=width,origin=origin)
    ratio,minimum=number(ratio,positive=True),number(minimum,positive=True)
    if ratio < 1 or type(stack) is not int or stack < 3:
        raise ContractError('FOOTPRINT_TRIAL_PARAMETERS')
    rows=[]
    for side,step in [('BUY',-1),('SELL',1)]:
        hits=[]
        for k,r in bins.items():
            opposing=bins.get(k+step)
            if opposing is None:continue  # No denominator outside covered range.
            numerator=r[side];denominator=opposing['SELL' if side=='BUY' else 'BUY']
            if numerator >= minimum and (denominator==0 or numerator >= ratio*denominator):hits.append(k)
        runs=[];run=[]
        for k in hits:
            if run and k!=run[-1]+1:
                if len(run)>=stack:runs.append(tuple(run))
                run=[]
            run.append(k)
        if len(run)>=stack:runs.append(tuple(run))
        rows.append({'side':side,'qualifying_bins':hits,'stacks':runs})
    result={'rows':rows,'units':'EXECUTED_BASE','tape_id':tape.id,
            'zero_denominator':'ABSOLUTE_MINIMUM_REQUIRED_NO_INFINITY',
            'diagonal':'BUY_AT_P_VS_SELL_P_MINUS_BIN; SELL_AT_P_VS_BUY_P_PLUS_BIN'}
    if isinstance(tape,AggregateBinWindow):
        buy=sum((number(row['BUY']) for row in bins.values()),D(0))
        sell=sum((number(row['SELL']) for row in bins.values()),D(0))
        result.update(tape_id=None,aggregate_bin_id=tape.id,source_hash=tape.source_hash,
                      chronology='NOT_AVAILABLE_FROM_AGGREGATE_BINS',source_operation=tape.source_operation,timeframe=tape.timeframe,
                      grid_width=tape.width,grid_origin=tape.origin,price_convention=tape.price_convention,
                      rounding=tape.rounding,provider_bucket_size=tape.provider_bucket_size,
                      coverage_from=tape.coverage_from,coverage_to=tape.coverage_to,
                      buy_volume=buy,sell_volume=sell,delta=buy-sell,
                      returned_bins=len(tape.bins),reported_total_bins=len(tape.bins),
                      coverage='PROVIDER_REPORTED_COMPLETE_TAPE_AND_DISPLAYED_BINS',
                      qualification=('LIVE_PROVIDER_REPORTED_BINS; NOT_METHOD_OR_SOURCE_CERTIFICATION'
                          if tape.mode=='LIVE' else 'OFFLINE_SCOPED_NOT_LIVE_CERTIFIED'))
    return result


def aggression_attempts(attempts, response, *, direction, lo, hi, max_progress, minimum_aggression):
    """Comparable complete executions, then later price response; no intent."""
    if direction not in {-1,1} or len(attempts)<2:
        raise ContractError('COMPARABLE_REPEATED_ATTEMPTS_REQUIRED')
    lo,hi,max_progress,minimum_aggression=map(number,(lo,hi,max_progress,minimum_aggression))
    if lo>hi or max_progress<0 or minimum_aggression<=0:
        raise ContractError('AGGRESSION_REFERENCE_BOUNDS')
    all_tapes=[*attempts,response];first=attempts[0];prior=utc(first.start)
    durations=[];rows=[]
    for t in all_tapes:
        t.require_complete()
        if (t.native_symbol!=first.native_symbol or t.venue!=first.venue or t.tick!=first.tick
                or t.mode!=first.mode or utc(t.start)<prior or not t.trades):raise ContractError('ATTEMPT_SCOPE_OR_ORDER')
        prior=utc(t.end)
    side='BUY' if direction==1 else 'SELL'
    for t in attempts:
        durations.append((utc(t.end)-utc(t.start)).total_seconds())
        aggression=sum((x.base for x in t.trades if x.aggressor==side and lo<=x.price<=hi),D(0))
        progress=max(D(0),direction*(t.trades[-1].price-t.trades[0].price))
        rows.append({'aggression':aggression,'progress':progress,'source_id':t.id,'source_hash':t.source_hash})
    if len(set(durations))!=1:raise ContractError('ATTEMPTS_DURATION_MISMATCH')
    later_response=direction*(response.trades[-1].price-attempts[-1].trades[-1].price)<0
    absorption=all(r['aggression']>=minimum_aggression and r['progress']<=max_progress for r in rows) and later_response
    exhaustion=all(b['aggression']<a['aggression'] and b['progress']<a['progress'] for a,b in zip(rows,rows[1:]))
    return {'absorption_candidate':absorption,'exhaustion_candidate':exhaustion,
            'directional_exhaustion_response':exhaustion and later_response,
            'later_opposing_response':later_response,'attempts':rows,'institutional_identity':None,
            'response_tape_id':response.id,'response_source_hash':response.source_hash,
            'available_at':max((t.available_at for t in all_tapes),key=utc),
            'received_at':max((t.received_at for t in all_tapes),key=utc),
            'rival':'DELAYED_BREAKOUT_OR_ORDINARY_TWO_WAY_EXECUTION'}


ORDERFLOW_TIMEFRAMES = {'1m': 60, '5m': 300, '15m': 900, '1h': 3600}
RELATIONSHIP_TIMEFRAMES = {'15m': 900, '1h': 3600, '4h': 14400}


def _verified_instrument(instrument, received_at):
    if (not isinstance(instrument, Instrument) or instrument.identity_status != 'EXCHANGE_VERIFIED'
            or instrument.captured_at_utc is None
            or utc(instrument.captured_at_utc) > utc(received_at)):
        raise ContractError('LIVE_SOURCE_INSTRUMENT_UNVERIFIED')


def live_aggregate_bins(data, *, instrument, received_at, source_hash, origin=D(0)):
    """Bind a live orderflow_read candle to the strict aggregate-bin contract.

    The caller still declares the provider's observed bucket width and grid
    origin. Completeness, adjacency, arithmetic and symbol identity are checked
    by basis_aggregate_bins; LIVE mode never weakens them.
    """
    _verified_instrument(instrument, received_at)
    candle = data.get('candle') if isinstance(data, dict) else None
    if (not isinstance(candle, dict) or candle.get('timeframe') not in ORDERFLOW_TIMEFRAMES
            or data.get('symbol') != instrument.native_symbol):
        raise ContractError('AGGREGATE_FLOW_SCOPE_OR_TIME')
    return basis_aggregate_bins(data, instrument=instrument, timeframe=candle['timeframe'],
        start=candle.get('open'), end=candle.get('close'), received_at=received_at,
        source_hash=source_hash, width=data.get('bucketSize'), origin=origin, mode='LIVE')


def orderflow_flow_totals(data, *, instrument, received_at, source_hash):
    """Retain executed buy/sell totals separately from displayed-bin completeness.

    A capped response can still describe exactly the covered subwindow. The
    returned ``complete_window`` refers to the requested candle, not to the
    covered subwindow, and the scope names that distinction explicitly.
    """
    _verified_instrument(instrument, received_at)
    candle = data.get('candle') if isinstance(data, dict) else None
    if (not isinstance(data, dict) or data.get('symbol') != instrument.native_symbol
            or data.get('exchange') != 'binance' or data.get('market') != 'futures'
            or data.get('evidenceType') != 'executed_trades'
            or not isinstance(data.get('units'), dict) or data['units'].get('volume') != 'base asset'
            or not source_hash or not isinstance(candle, dict)
            or candle.get('timeframe') not in ORDERFLOW_TIMEFRAMES
            or candle.get('complete') is not True or data.get('dataAvailable') is not True):
        raise ContractError('AGGREGATE_FLOW_SCOPE_OR_TIME')
    start, end = utc(candle.get('open')), utc(candle.get('close'))
    seconds = ORDERFLOW_TIMEFRAMES[candle['timeframe']]
    if ((end - start).total_seconds() != seconds or start.timestamp() % seconds
            or end > utc(received_at)
            or not start <= utc(data.get('from')) <= utc(data.get('to')) <= end):
        raise ContractError('AGGREGATE_FLOW_WINDOW')
    buy, sell = number(data.get('buyVolume')), number(data.get('sellVolume'))
    delta = number(data.get('delta'))
    if buy < 0 or sell < 0 or abs((buy - sell) - delta) > D('0.000001'):
        raise ContractError('AGGREGATE_FLOW_TOTAL_MISMATCH')
    covered = data.get('coveredSeconds')
    complete_window = data.get('coverageComplete') is True and data.get('capped') is False
    return {'buy_volume': buy, 'sell_volume': sell, 'delta': delta,
        'units': 'BASE_ASSET', 'complete_window': complete_window,
        'coverage_complete': data.get('coverageComplete') is True,
        'capped': data.get('capped') is True,
        'covered_seconds': number(covered) if covered is not None else None,
        'requested_minutes': data.get('requestedMinutes'),
        'requested_candle': {'open': candle.get('open'), 'close': candle.get('close'),
                             'timeframe': candle['timeframe']},
        'covered_from': data.get('from'), 'covered_to': data.get('to'),
        'scope': ('PROVIDER_REPORTED_EXECUTED_TOTALS; COMPLETE_REQUESTED_CANDLE'
                  if complete_window else
                  'PROVIDER_REPORTED_EXECUTED_TOTALS; PARTIAL_CANDLE_COVERED_SUBWINDOW; '
                  'NOT_FULL_REQUESTED_CANDLE'),
        'source_operation': 'orderflow_read'}


def derivatives_observation(data, *, instrument, received_at, source_hash):
    """Field-specific derivatives point adapter.

    A response timestamp is the observation time. The summary trend is a set of
    provider-computed statistics, not a dated series, and the response does not
    contain an aligned mark/index pair; those claims remain unavailable.
    """
    _verified_instrument(instrument, received_at)
    if (not isinstance(data, dict) or data.get('symbol') != instrument.native_symbol
            or data.get('exchange') != 'binance' or data.get('market') != 'futures'
            or not source_hash or not isinstance(data.get('asOfUtc'), str)):
        raise ContractError('DERIVATIVES_SCOPE_OR_IDENTITY')
    as_of = utc(data['asOfUtc'])
    fetched = data.get('fetchedAt')
    if type(fetched) is not int or fetched <= 0 or as_of > utc(received_at):
        raise ContractError('DERIVATIVES_TIMESTAMP_ORDER')
    units = data.get('openInterestUnits')
    if units not in {'quote notional', 'native', 'contracts'}:
        raise ContractError('DERIVATIVES_OI_UNITS')
    oi = number(data.get('openInterest'), positive=True)
    notional = number(data.get('openInterestNotional'), positive=True)
    funding = data.get('funding')
    if not isinstance(funding, dict):
        raise ContractError('DERIVATIVES_FUNDING_FIELDS')
    interval = funding.get('intervalHours')
    if type(interval) is not int or interval <= 0:
        raise ContractError('DERIVATIVES_FUNDING_INTERVAL')
    next_ms = funding.get('nextFundingTime')
    next_at = None
    if next_ms is not None:
        if type(next_ms) is not int or next_ms <= 0:
            raise ContractError('DERIVATIVES_FUNDING_TIME')
        next_at = datetime.fromtimestamp(next_ms / 1000, tz=timezone.utc).isoformat()
    trend = data.get('openInterestTrend')
    trend_summary = None
    if isinstance(trend, dict):
        trend_summary = {key: number(trend[key]) for key in
                         ('last', 'min', 'max', 'mean', 'median') if trend.get(key) is not None}
        trend_summary.update(defined=trend.get('defined'), of=trend.get('of'))
    ratios = {}
    for key in ('longShortRatio', 'topTraderRatio'):
        if data.get(key) is not None:
            ratios[key] = number(data[key], positive=True)
    basis = number(data.get('basisPercent')) if data.get('basisPercent') is not None else None
    taker = number(data.get('takerDelta')) if data.get('takerDelta') is not None else None
    current=number(funding['current']) if funding.get('current') is not None else None
    percent=number(funding['currentPercent']) if funding.get('currentPercent') is not None else None
    settled=number(funding['lastSettledRate']) if funding.get('lastSettledRate') is not None else None
    annual=number(funding['annualisedPercent']) if funding.get('annualisedPercent') is not None else None
    return {'as_of': data['asOfUtc'], 'fetched_at_ms': fetched,
        'open_interest': oi, 'open_interest_notional': notional,
        'open_interest_units': units, 'open_interest_notional_units':'USDT',
        'open_interest_trend': trend_summary,
        'funding': {'current':current,'current_units':'FRACTION','current_kind':'PROVIDER_REPORTED_CURRENT',
                    'current_percent':percent,'annualised_percent':annual,
                    'last_settled_rate':settled,'last_settled_units':'FRACTION','last_settled_at':None,
                    'interval_hours':interval,'interval_seconds':interval*3600,'next_funding_time':next_at,
                    'history_summary': funding.get('history')
                        if isinstance(funding.get('history'), dict) else None},
        'basis_percent':basis,'provider_basis_fraction':basis/100 if basis is not None else None,
        'aligned_mark_index_basis':None,'taker_delta':taker,**ratios,
        'scope': 'PROVIDER_REPORTED_DERIVATIVES_POINT; NO_DATED_OI_SERIES; '
                 'NO_ALIGNED_MARK_INDEX_PAIR; RATIO_POPULATION_AND_WINDOW_UNVERIFIED',
        'source_operation': 'market_derivatives'}


def relationships_observation(data, *, instruments, benchmark, received_at, source_hash):
    """Selected aligned-return diagnostics, never a dated sector membership."""
    if not isinstance(data, dict) or not source_hash:
        raise ContractError('RELATIONSHIPS_SCOPE')
    symbols = data.get('symbols')
    if (not isinstance(symbols, list) or not 2 <= len(symbols) <= 10
            or len(set(symbols)) != len(symbols) or benchmark not in symbols
            or any(s not in instruments for s in symbols)):
        raise ContractError('RELATIONSHIPS_SYMBOLS')
    for native in symbols:
        _verified_instrument(instruments[native], received_at)
    if (data.get('benchmark') != benchmark
            or data.get('timeframe') not in RELATIONSHIP_TIMEFRAMES
            or data.get('returnType') != 'log'
            or type(data.get('rollingWindow')) is not int or data['rollingWindow'] < 2):
        raise ContractError('RELATIONSHIPS_SCOPE')
    rows = data.get('relationships')
    expected = set(symbols) - {benchmark}
    if (not isinstance(rows, list) or not rows
            or {row.get('symbol') for row in rows if isinstance(row, dict)} != expected
            or any(not isinstance(row, dict) for row in rows)):
        raise ContractError('RELATIONSHIPS_ROWS')
    # The provider sample echoed the aligned window on each relationship row,
    # not necessarily at the top level. Accept either only when all agree.
    windows = {(row.get('from'), row.get('to')) for row in rows}
    declared = (data.get('from'), data.get('to'))
    if declared[0] is not None or declared[1] is not None:
        windows.add(declared)
    if len(windows) != 1:
        raise ContractError('RELATIONSHIPS_ALIGNMENT')
    start_ms, end_ms = windows.pop()
    if type(start_ms) is not int or type(end_ms) is not int or start_ms >= end_ms:
        raise ContractError('RELATIONSHIPS_WINDOW')
    end_at = datetime.fromtimestamp(end_ms, tz=timezone.utc).isoformat()
    if utc(end_at) > utc(received_at):
        raise ContractError('RELATIONSHIPS_CLOCK')
    assets = []
    for row in rows:
        if (row.get('benchmark') != benchmark or row.get('from') != start_ms
                or row.get('to') != end_ms):
            raise ContractError('RELATIONSHIPS_ALIGNMENT')
        correlation = number(row.get('correlation'))
        if not -1 <= correlation <= 1:
            raise ContractError('RELATIONSHIPS_CORRELATION')
        observations = row.get('observations')
        if type(observations) is not int or observations <= 0:
            raise ContractError('RELATIONSHIPS_OBSERVATIONS')
        assets.append({'symbol': row['symbol'], 'correlation': correlation,
            'beta': number(row.get('beta')), 'r_squared': number(row.get('rSquared')),
            'asset_return_pct': number(row.get('assetReturnPct')),
            'benchmark_return_pct': number(row.get('benchmarkReturnPct')),
            'relative_return_pct': number(row.get('relativeReturnPct')),
            'alpha_per_bar_pct': number(row.get('alphaPerBarPct')),
            'rolling_correlation': number(row.get('rollingCorrelation'))
                if row.get('rollingCorrelation') is not None else None,
            'downside_correlation': number(row.get('downsideCorrelation'))
                if row.get('downsideCorrelation') is not None else None,
            'upside_correlation': number(row.get('upsideCorrelation'))
                if row.get('upsideCorrelation') is not None else None,
            'observations': observations,
            'lead_lag': row.get('leadLag') if isinstance(row.get('leadLag'), dict) else None,
            'spread': row.get('spread') if isinstance(row.get('spread'), dict) else None})
    return {'benchmark': benchmark, 'symbols': sorted(symbols),
        'timeframe': data['timeframe'], 'return_type': 'log',
        'rolling_window': data['rollingWindow'], 'from_epoch_seconds': start_ms,
        'to_epoch_seconds': end_ms, 'to_utc': end_at,
        'assets': sorted(assets, key=lambda item: item['symbol']),
        'scope': 'PROVIDER_REPORTED_ALIGNED_RETURN_DIAGNOSTICS; LATEST_WINDOW; '
                 'FROM_TO_EPOCH_SEMANTICS_UNVERIFIED; NO_DATED_SECTOR_MEMBERSHIP; '
                 'NOT_PREDICTION_OR_VETO',
        'source_operation': 'market_relationships'}


def liquidations(rows, *, native_symbol, venue, start, end, coverage, source_hash, available_at=None):
    symbol(native_symbol)
    if coverage not in {'COMPLETE','SAMPLED','MODELED'} or not source_hash or utc(start)>=utc(end):
        raise ContractError('LIQUIDATION_COVERAGE_REQUIRED')
    if available_at is not None and utc(available_at)<utc(end):
        raise ContractError('LIQUIDATION_AVAILABLE_BEFORE_WINDOW_END')
    if coverage=='MODELED':
        return {'classification':'MODELED_CLUSTERS_NOT_OBSERVED','observed_notional_usdt':None,'coverage':coverage}
    total=D(0);ids=set();observed=[];by_side={'BUY':D(0),'SELL':D(0),'UNSPECIFIED':D(0)}
    for r in rows:
        if (r['native_symbol']!=native_symbol or r['venue']!=venue
                or not isinstance(r['id'],str) or not r['id'] or r['id'] in ids
                or not utc(start)<=utc(r['at'])<utc(end) or r['kind']!='OBSERVED_FORCED_EXECUTION'):
            raise ContractError('FORCED_ORDER_IDENTITY_OR_WINDOW')
        notional=number(r['price'],positive=True)*number(r['base'],positive=True)
        side=r.get('side');by_side[side if side in {'BUY','SELL'} else 'UNSPECIFIED']+=notional
        total+=notional;ids.add(r['id'])
        observed.append((r['id'],r['at']))
    return {'classification':'OBSERVED_FORCED_EXECUTIONS','observed_notional_usdt':total,
            'coverage':coverage,'notional_units':'USDT','source_hash':source_hash,
            'market_total_estimate':None,'known_at':end,'available_at':available_at,'window_start':start,
            'observed_events':sorted(observed,key=lambda item:(utc(item[1]),item[0])),
            'observed_notional_by_execution_side_usdt':by_side,
            'native_symbol':native_symbol,'venue':venue}
