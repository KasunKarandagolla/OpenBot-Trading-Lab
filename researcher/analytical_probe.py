"""Bounded Local numerical qualification, with per-column failure isolation.

This command records source evidence. It cannot enable a production capability.
"""
from decimal import Decimal as D
from .basis import BasisMCP
from .binance import OfficialResearchAPI
from .contracts import ContractError, now_utc, number, digest, encode
from .pack_contracts import (CORE_COLUMNS,OPTIONAL_COLUMNS,EARLY,QUIET_NEAR,CORRECTIONS,
    early_oracle,quiet_near_oracle,correction_oracle,VERSION)
from .screening import closed_cutoff,safe_error
from .transport import PublicHTTP


def independent_column(label,bars):
    """Reference arithmetic does not execute the compiler's expression DAG."""
    from .numerics import (true_ranges,wilder_atr,normalized_width,compression,
        efficiency,relative_quote_volume)
    b=bars[-1];tr=true_ranges(bars)[-1]
    if label=='close':return b.close
    if label=='tr':return tr
    if label=='atr14':return wilder_atr(bars)[-1]
    if label=='width16':return normalized_width(bars,16,tick=D('1e-100'))
    if label=='quiet_percentile':return compression(bars,tick=D('1e-100'))['past_percentile']
    if label=='efficiency16':
        v=efficiency(bars);return 1+v if v is not None else D(0)
    if label=='progress16':return b.close/bars[-17].close
    if label=='prior_high16':return max(x.high for x in bars[-17:-1])
    if label=='prior_low16':return min(x.low for x in bars[-17:-1])
    if label=='tr_fraction':return tr/bars[-2].close
    if label=='displacement':
        a=wilder_atr(bars)[-2];return 1+tr/a if a else D(0)
    if label=='body_fraction':return abs(b.close-b.open)/(b.high-b.low) if b.high>b.low else D(0)
    if label=='quote_rvol32':
        v=relative_quote_volume(bars);return 1+v if v is not None else D(0)
    if label in EARLY:return early_oracle(bars)[label]
    if label in QUIET_NEAR:return quiet_near_oracle(bars)[label]
    if label in CORRECTIONS:return correction_oracle(bars)[label]
    raise ContractError('ORACLE_FORMULA_NOT_IMPLEMENTED')


def qualify_selected(*,environment,native_symbol='BTCUSDT',timeframe='1h',api=None,client=None,clock=now_utc):
    if environment!='CODEX_LOCAL':raise ContractError('LOCAL_ONLY_ANALYTICAL_PROBE')
    if timeframe not in {'1h','15m'}:raise ContractError('TIMEFRAME_UNSUPPORTED')
    at=clock();cutoff=closed_cutoff(at,timeframe)
    columns={c.id:c for c in (*CORE_COLUMNS,*OPTIONAL_COLUMNS)}
    expressions={k:c.expression for k,c in columns.items()}|EARLY|QUIET_NEAR|CORRECTIONS
    report={'schema_version':'openbot.analytical-oracle.6a','environment':environment,
        'native_symbol':native_symbol,'timeframe':timeframe,'cutoff':cutoff,'version':VERSION,
        'started_at_utc':at,'checks':[],'failures':[],'production_enabled':False,'full_universe_qualified':False,
        'expected_columns':list(expressions),'not_evaluated_columns':list(expressions),
        'reference_arithmetic':'INDEPENDENT_NUMERICS_NOT_COMPILED_DAG',
        'interpretation':'SELECTED_SOURCE_SEMANTICS_ONLY; NOT_PROSPECTIVE_SHORTLIST_OR_QUOTA_PROOF'}
    api=api or OfficialResearchAPI()
    if client is None:
        from .settings import ordinary_basis_limit
        allowance = ordinary_basis_limit()
        if allowance is None:
            raise ContractError('BASIS_WORKLOAD_NOT_AUTHORIZED')
        client = BasisMCP(PublicHTTP(max_requests=allowance,basis_auth_required=True),
                          qualification=True,session6a=True)
    try:
        client.connect()
        inventory=api.inventory();members={i.native_symbol:i for i in inventory.instruments}
        report['inventory']={'content_sha256':inventory.content_sha256,'eligible_contracts':len(inventory.eligible_symbols),
            'mode':inventory.mode,'captured_at_utc':inventory.captured_at_utc}
        if native_symbol not in members:raise ContractError('EXACT_ELIGIBLE_CONTRACT_REQUIRED')
        report['instrument']=members[native_symbol]
        bars,source=api.klines(members[native_symbol],timeframe=timeframe,cutoff=cutoff,bars=300)
        report['independent_source']=source
        data=client.call('market_candles',{'exchange':'binance','market':'futures','symbol':native_symbol,
            'timeframe':timeframe,'bars':300,'withDerivatives':False})
        # Preserve diagnostic source clocks even when an advancing/stale bar fails.
        report['source_window']={k:data.get(k) for k in ('from','to','closedBars','evidence','symbol','timeframe')}
        from .observations import candle_observation,WIDTHS
        try:
            candle_observation(data,requested_symbol=native_symbol,timeframe=timeframe,
                max_bars=300,
                received_at=client.http.receipts[-1]['received_at_utc'],
                schema_hash=digest(encode(client.tools['market_candles']['inputSchema']).encode()),
                response_hash=client.http.receipts[-1]['response_sha256'])
            report['time_integrity']='VERIFIED_SELECTED_SOURCE_RECEIPT'
        except ContractError as error:
            # A clock discrepancy must block qualification, but need not hide
            # arithmetic on independently aligned already-closed source bars.
            if str(error)!='CLOSED_BAR_CUTOFF_MISMATCH':raise
            report['time_integrity']='UNQUALIFIED_NO_CAUSAL_OR_LIVE_PROMOTION'
            report['failures'].append({'code':safe_error(error),'phase':'TEMPORAL_VALIDATION',
                'receipt':client.http.receipts[-1]})
        same=[b for b in bars if data['from']<=b.open_ms//1000<=data['to']]
        if (not same or same[-1].end!=cutoff or same[0].open_ms//1000!=data['from']
                or len(same)!=data['closedBars']):raise ContractError('ORACLE_SOURCE_CUTOFF_MISMATCH')
        by={b.open_ms//1000:i for i,b in enumerate(same)}
        for label,expression in expressions.items():
            try:
                value=client.call('formula_evaluate',{'ref':data['ref'],'expression':expression,
                    'reduce':'tail','includeForming':False})
                if (value.get('symbol')!=native_symbol or value.get('exchange')!='binance'
                        or value.get('market')!='futures' or value.get('timeframe')!=timeframe
                        or value.get('bars')!=len(same)
                        or not 1<=len(value.get('tailTimes',[]))<=20
                        or len(value['tailTimes'])!=len(value.get('tail',[]))
                        or value['tailTimes'][-1]!=same[-1].open_ms//1000
                        or any(type(t) is not int for t in value['tailTimes'])
                        or len(set(value['tailTimes']))!=len(value['tailTimes'])
                        or 'expression' in value and value['expression']!=expression):
                    raise ContractError('ORACLE_SOURCE_IDENTITY')
                if any(b-a!=WIDTHS[timeframe] for a,b in zip(value['tailTimes'],value['tailTimes'][1:])):
                    raise ContractError('ORACLE_TAIL_CLOCK')
                checks=[]
                for t,v in zip(value['tailTimes'],value['tail']):
                    if t not in by:raise ContractError('ORACLE_UNALIGNED_TAIL')
                    prefix=same[:by[t]+1]
                    expected=independent_column(label,prefix)
                    actual=number(v) if v is not None else None
                    tolerance=max(D('1e-10'),abs(expected)*D('1e-10')) if expected is not None else None
                    checks.append({'open_seconds':t,'actual':actual,'expected_encoded':expected,
                        'tolerance':tolerance,'passed':actual is None if expected is None else
                            actual is not None and abs(actual-expected)<=tolerance})
                report['checks'].append({'column':label,'formula_sha256':digest(expression.encode()),
                    'comparisons':checks,'passed':all(c['passed'] for c in checks),
                    'receipt':client.http.receipts[-1]})
                report['not_evaluated_columns'].remove(label)
            except (ContractError,KeyError,TypeError,ValueError) as error:
                receipt=getattr(error,'receipt',None) or (client.http.receipts[-1] if client.http.receipts else None)
                code=safe_error(error)
                report['failures'].append({'column':label,'code':code,'phase':'COLUMN',
                    'receipt':receipt,'formula_sha256':digest(expression.encode())})
                if code in {'HTTP_403','HTTP_418','HTTP_429','HTTP_451','ROUTE_DISABLED','REQUEST_BUDGET_EXHAUSTED','PROVIDER_BUSY_COOLDOWN'}:break
    except (ContractError,KeyError,TypeError,ValueError) as error:
        report['failures'].append({'code':safe_error(error),'phase':'SOURCE_WINDOW_STOPPED',
            'receipt':getattr(error,'receipt',None) or (client.http.receipts[-1] if client.http.receipts else None)})
    report['receipts']=[*api.http.receipts,*client.http.receipts]
    report['operation_status']='PARTIAL' if report['checks'] else 'BLOCKED_OR_UNQUALIFIED'
    report['sample_passed']=(bool(report['checks']) and not report['failures']
        and not report['not_evaluated_columns'] and all(c['passed'] for c in report['checks']))
    report['numeric_passed']=(bool(report['checks']) and not report['not_evaluated_columns']
        and all(c['passed'] for c in report['checks']))
    report['completed_at_utc']=clock()
    return report


def qualify_d82_basis(*, environment, samples, participation=False, contract_only=False,
                      api=None, client=None, clock=now_utc):
    """Narrow exact-universe screen and aligned Binance arithmetic qualification."""
    import time
    from .inventory import InventorySnapshot
    from .numerics import validate_bars
    from .pack_contracts import contracts, make_remote_pack
    from .research_evidence import qualify_screen_reading
    from .screening import BasisScreenSource, PartitionEngine, RequestBudget
    from .settings import load_config, ordinary_basis_limit

    if environment != 'CODEX_LOCAL' or not samples or len(set(samples)) != len(samples):
        raise ContractError('D82_QUALIFICATION_SCOPE_REQUIRED')
    if contract_only and (len(samples) != 1 or participation):
        raise ContractError('D82_CONTRACT_PROBE_REQUIRES_ONE_SYMBOL')
    allowance = ordinary_basis_limit() if client is None else getattr(client.http, 'remaining', None)
    if client is None and allowance is None:
        raise ContractError('BASIS_WORKLOAD_NOT_AUTHORIZED')
    started = time.monotonic()
    def remaining():
        return 900 - (time.monotonic()-started)

    api = api or OfficialResearchAPI(PublicHTTP(max_requests=None,binance_weighted=True,
        runtime_remaining=remaining),max_sample_symbols=None,max_sample_calls=None)
    client = client or BasisMCP(PublicHTTP(max_requests=allowance,runtime_remaining=remaining,
                                         basis_auth_required=True),
                               session6a=True,qualification=True)
    client.connect()
    inventory = api.inventory()
    if not isinstance(inventory, InventorySnapshot) or inventory.mode != 'VERIFIED_INVENTORY':
        raise ContractError('LIVE_INVENTORY_PARTIAL')
    members = {m.native_symbol:m for m in inventory.instruments}
    if not set(samples) <= members.keys():
        raise ContractError('EXACT_ELIGIBLE_CONTRACT_REQUIRED')
    source_schema = client.tools['screener_run']['inputSchema']
    schema_hash = digest(encode(source_schema).encode())
    freeze = clock()
    specs = contracts()
    out = {'schema_version':'openbot.d82-basis-coverage.v1','environment':environment,
           'venue':'BINANCE_USDM','inventory':inventory.report(),
           'screen_schema_sha256':schema_hash,'packs':{},'sample_symbols':list(samples),
           'http_allowance':allowance,'quota_charged_units':None}
    engine = PartitionEngine(BasisScreenSource(client),RequestBudget(None,retry_calls=2,
        interval_seconds=1,runtime_remaining=remaining),partition_size=load_config()['external_discovery']['partition_size'],
        deferred_tool_recovery=True,transport_remaining=lambda:client.http.remaining)
    timeframes = ('15m','1h','4h')
    cutoffs = {tf:closed_cutoff(freeze,tf) for tf in timeframes}
    if contract_only:
        instrument = members[samples[0]]
        out['contract_probe'] = {
            tf: _probe_screen_window(client, api, instrument, tf, cutoffs[tf])
            for tf in timeframes
        }
        out['receipts'] = [*api.http.receipts, *client.http.receipts]
        out['elapsed_seconds'] = round(time.monotonic()-started, 3)
        return out
    for prefix in ('CORE','PARTICIPATION') if participation else ('CORE',):
        packs = [make_remote_pack(prefix+'_'+tf.upper(),inventory.eligible_symbols) for tf in timeframes]
        results = engine.run_interleaved(inventory,packs,cutoffs)
        for pack in packs:
            result = results[pack.timeframe]
            observations = result.pop('observations')
            by_symbol = {(o['instrument']['native_symbol'],o['measurement_id']):qualify_screen_reading(o)
                         for o in observations}
            result['pack_contract_sha256'] = digest(encode(specs[pack.id]).encode())
            checks = []
            column_specs = {row['id']:row for row in specs[pack.id]['columns']}
            for name in samples:
                try:
                    bars, source = api.klines(members[name],timeframe=pack.timeframe,
                                              cutoff=cutoffs[pack.timeframe],bars=300)
                    validate_bars(bars,cutoff=cutoffs[pack.timeframe],require_current=True)
                    for label, expression, units, history in pack.columns:
                        observation = by_symbol.get((name,label),{})
                        actual = observation.get('value')
                        count = observation.get('observed_history_bars')
                        expected = None
                        if type(count) is int and history <= count <= len(bars):
                            expected = independent_column(label,bars[-count:])
                            if column_specs[label]['encoding']=='POSITIVE_MINUS_ONE':
                                expected = expected-1 if expected is not None and expected>0 else None
                        tolerance = D('1e-10')
                        checks.append({'symbol':name,'column':label,'formula_sha256':digest(expression.encode()),
                            'units':units,'required_bars':history,'observed_bars':count,
                            'independent_source_sha256':source['source_response_sha256'],
                            'basis_source_sha256':observation.get('source_response_hash'),
                            'actual':actual,'expected':expected,'tolerance':tolerance,
                            'passed':actual is not None and expected is not None and
                                      abs(number(actual)-number(expected))<=tolerance})
                except (ContractError,OSError,KeyError,TypeError,ValueError) as error:
                    checks.append({'symbol':name,'reason':safe_error(error),'passed':False})
            result['sample_checks'] = checks
            result['field_accounting'] = {
                label: sorted(name for name in result['returned_symbols']
                    if type(by_symbol.get((name,label),{}).get('observed_history_bars')) is int
                    and by_symbol[name,label]['observed_history_bars'] >= history
                    and by_symbol[name,label].get('value') is not None)
                for label,_,_,history in pack.columns}
            out['packs'][pack.id] = result
    out['receipts'] = [*api.http.receipts,*client.http.receipts]
    out['elapsed_seconds'] = round(time.monotonic()-started,3)
    return out



def _probe_screen_window(client, api, instrument, timeframe, cutoff):
    """Compare exact screener rows, provider history and a contiguous venue window."""
    from dataclasses import replace
    from .contracts import utc
    from .numerics import validate_bars
    from .observations import WIDTHS, candle_observation
    from .pack_contracts import SCREEN_HISTORY_WITNESS, make_remote_pack
    from .screening import BasisScreenSource, normalize_columns

    name = instrument.native_symbol
    pack = make_remote_pack('CORE_' + timeframe.upper(), (name,))
    # This candidate witness is diagnostic until its gap and closed-window
    # semantics are confirmed. It never populates observed_history_bars.
    columns = tuple(c for c in pack.columns if c[0] in {'close', 'quiet_percentile', 'tr_fraction'})
    pack = replace(pack, columns=(*columns, ('history_witness', SCREEN_HISTORY_WITNESS, 'BARS', 1)))
    result = {'cutoff':cutoff, 'production_qualified':False}
    try:
        data, receipt = BasisScreenSource(client).screen((name,), pack)
        result['provider_counts'] = {k:data.get(k) for k in ('screened','evaluated','returned','truncated')}
        coverage, readings = normalize_columns((name,), data, receipt, pack=pack,
                                                 instruments={name:instrument}, cutoff=cutoff)
        result['returned_symbols'] = list(coverage.returned_symbols)
        result['screen_response_sha256'] = receipt['response_sha256']
        if name not in coverage.evaluated_symbols:
            result['screen_fault'] = coverage.failed_symbols.get(name, 'EXACT_SCREEN_ROW_UNAVAILABLE')
        candles = client.call('market_candles', {'exchange':'binance','market':'futures',
                              'symbol':name,'timeframe':timeframe,'bars':300,'withDerivatives':False})
        candle_receipt = client.http.receipts[-1]
        observed = candle_observation(candles, requested_symbol=name, timeframe=timeframe,
            max_bars=300, received_at=candle_receipt['received_at_utc'],
            schema_hash=digest(encode(client.tools['market_candles']['inputSchema']).encode()),
            response_hash=candle_receipt['response_sha256'])
        count = candles['closedBars']
        if (utc(observed.window_end_utc) != utc(cutoff) or
                candles['from'] + (count-1)*WIDTHS[timeframe] != candles['to']):
            raise ContractError('ORACLE_SOURCE_CUTOFF_MISMATCH')
        bars, source = api.klines(instrument, timeframe=timeframe, cutoff=cutoff, bars=count)
        validate_bars(bars, cutoff=cutoff, require_current=True)
        if (len(bars) != count or bars[0].open_ms//1000 != candles['from']
                or bars[-1].open_ms//1000 != candles['to']
                or bars[-1].close != observed.value):
            raise ContractError('ORACLE_SOURCE_CUTOFF_MISMATCH')
        result['history'] = {'basis_candle_count':count, 'binance_count':len(bars),
                             'first_open':candles['from'], 'last_open':candles['to'],
                             'basis_response_sha256':candle_receipt['response_sha256'],
                             'binance_response_sha256':source['source_response_sha256']}
        result['screen_history_count'] = next((r['observed_history_bars'] for r in readings), None)
        result['candidate_screen_witness'] = next((r['value'] for r in readings
                                                   if r['measurement_id'] == 'history_witness'), None)
        result['sample_checks'] = {}
        for row in readings:
            label = row['measurement_id']
            if label == 'history_witness' or count < row['required_closed_bars'] or row['value'] is None:
                continue
            expected = independent_column(label, bars)
            result['sample_checks'][label] = expected is not None and abs(row['value']-expected) <= D('1e-10')
    except (ContractError, OSError, KeyError, TypeError, ValueError) as error:
        result['fault'] = safe_error(error)
    return result
