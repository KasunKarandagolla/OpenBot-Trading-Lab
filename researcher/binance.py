"""Live official public API on the operator's authorized, ordinary host.

One bounded transport; no auth, redirects, alternate hosts or route recovery.
Only current aggregate data and selected histories under the physical I/O budget.
"""
from collections import OrderedDict
import time
from .contracts import ContractError, digest, now_utc
from .inventory import OfficialBinanceInventory, json_document
from .market import normalize_market
from .numerics import parse_klines
from .transport import ProviderError, PublicHTTP, bounded_retry_delay


class CachedPublicHTTP:
    """Short in-memory reuse; configuration never contains API payloads."""
    def __init__(self,http=None,*,clock=time.monotonic):
        # Preserve managed-host transport/trust settings. Never change routes
        # or retry a denial; on hosts without a proxy this is the normal route.
        self.http=http or PublicHTTP(max_requests=20)
        self.clock=clock;self.cache=OrderedDict();self.cache_hits=0

    @property
    def receipts(self):return self.http.receipts

    def configure_binance_weights(self, limits):
        configure = getattr(self.http, "configure_binance_weights", None)
        if configure is not None:
            configure(limits)

    def discard(self, endpoint, query):
        self.cache.pop((endpoint,tuple(sorted(query.items()))), None)

    def request(self,endpoint,*,query=None):
        key=(endpoint,tuple(sorted((query or {}).items())))
        now=self.clock()
        ttl=300 if endpoint=="binance_inventory" else 10 if query is None else 60
        if key in self.cache and now-self.cache[key][0]<ttl:
            self.cache.move_to_end(key)
            self.cache_hits+=1;return self.cache[key][1]
        response=self.http.request(endpoint,**({"query":query} if query else {}))
        self.cache[key]=(self.clock(),response)
        self.cache.move_to_end(key)
        if len(self.cache) > 64:
            self.cache.popitem(last=False)
        return response


class OfficialResearchAPI:
    def __init__(self,http=None,*,access_denial=None,max_sample_symbols=5,max_sample_calls=10,
                 retry_sleeper=None):
        # A fresh authorized host probes its normal official route. Existing
        # recorded denials can still be supplied; never clear one within a run.
        if (any(type(v) is not int or not 1 <= v <= 80 for v in
                (max_sample_symbols, max_sample_calls) if v is not None)
                or None in (max_sample_symbols, max_sample_calls)
                and not getattr(http, 'binance_weighted', False)):
            raise ContractError('BOUNDED_CLOSED_SAMPLE_REQUIRED')
        self.http=CachedPublicHTTP(http)
        self.retry_sleeper=retry_sleeper or time.sleep
        self.max_sample_symbols=max_sample_symbols;self.max_sample_calls=max_sample_calls
        self.access_denial=access_denial
        self.sample_symbols=set()
        self.sample_calls=0

    def _wait_to_retry(self,delay):
        remaining=getattr(self.http.http,'runtime_remaining',None)
        if delay is None or (remaining is not None and remaining()<=delay):
            return False
        self.retry_sleeper(delay)
        return True

    def inventory(self):
        source=OfficialBinanceInventory(self.http,access_denial=self.access_denial)
        try:return source.load(now_utc())
        except ProviderError as error:
            delay=bounded_retry_delay(error,1)
            if not self._wait_to_retry(delay):raise
            return source.load(now_utc())

    def pulse(self,inventory,*,partial=False,kinds=('ticker','book','premium')):
        if self.access_denial in {403,451}:raise ProviderError("RECORDED_BINANCE_ACCESS_DENIAL")
        if not kinds or len(kinds)!=len(set(kinds)) or not set(kinds)<={'ticker','book','premium'}:
            raise ContractError('PUBLIC_QUERY_REJECTED')
        out=[]
        for kind in kinds:
            try:
                response=self.http.request("binance_"+kind)
                out.append(normalize_market(json_document(response.body),kind=kind,inventory=inventory,
                    captured_at=response.receipt["received_at_utc"],response_hash=digest(response.body)))
            except ContractError as error:
                if not partial:raise
                from .screening import safe_error
                out.append({'kind':kind,'observations':[],'status':'SOURCE_FAILURE','faults':[safe_error(error)]})
        return out

    def klines(self,instrument,*,timeframe,cutoff,bars=300):
        from .contracts import utc
        from .observations import WIDTHS
        if self.access_denial in {403,451}:raise ProviderError("RECORDED_BINANCE_ACCESS_DENIAL")
        if instrument.identity_status!="EXCHANGE_VERIFIED":raise ContractError("KLINES_REQUIRE_VERIFIED_IDENTITY")
        names=self.sample_symbols|{instrument.native_symbol}
        if (self.max_sample_symbols is not None and len(names)>self.max_sample_symbols
                or self.max_sample_calls is not None and self.sample_calls>=self.max_sample_calls):
            raise ContractError("SELECTED_SAMPLE_BUDGET_EXHAUSTED")
        if (timeframe not in WIDTHS or type(bars) is not int or not 1<=bars<=300
                or int(utc(cutoff).timestamp())%WIDTHS[timeframe]
                or utc(cutoff)>utc(now_utc())):
            raise ContractError("BOUNDED_CLOSED_SAMPLE_REQUIRED")
        self.sample_symbols=names;self.sample_calls+=1
        query={"symbol":instrument.native_symbol,"interval":timeframe,"limit":bars,
               "endTime":int(utc(cutoff).timestamp()*1000)-1}
        try:response=self.http.request("binance_klines",query=query)
        except ProviderError as error:
            # A finite retry of the identical endTime query preserves chronology.
            # Transient failures back off; long Retry-After values defer the
            # retry rather than being shortened. Denials/rate limits never retry.
            delay=bounded_retry_delay(error,1)
            if (self.max_sample_calls is not None and self.sample_calls>=self.max_sample_calls
                    or not self._wait_to_retry(delay)):
                raise
            self.sample_calls+=1
            response=self.http.request('binance_klines',query=query)
            response.receipt['selected_history_recovery_of']=error.receipt.get('response_sha256')
            response.receipt['selected_history_recovery_reason']=str(error)
            response.receipt['selected_history_recovery_wait_seconds']=delay
        try:
            data=parse_klines(json_document(response.body),native_symbol=instrument.native_symbol,
                timeframe=timeframe,cutoff=cutoff,receipt=response.receipt,requested_bars=bars)
        except ContractError:
            self.http.discard('binance_klines', query)
            raise
        if instrument.onboard_at_utc and data[0].open_ms<int(utc(instrument.onboard_at_utc).timestamp()*1000):
            # The listing bar may open just before intrabar activation; older
            # complete bars must never be assigned to the current contract.
            from .observations import WIDTHS
            if data[0].end_ms<=int(utc(instrument.onboard_at_utc).timestamp()*1000):
                raise ContractError('HISTORY_BEFORE_CURRENT_CONTRACT_LISTING')
        from .observations import iso_seconds
        return data,{"requested_bars":bars,"returned_bars":len(data),"native_symbol":instrument.native_symbol,
            "timeframe":timeframe,"cutoff":cutoff,"source_response_sha256":digest(response.body),
            "returned_start_utc":iso_seconds(data[0].open_ms//1000),"returned_end_utc":data[-1].end,
            "receipt":response.receipt,"closed_bar_semantics":"OPEN_MS; CLOSE_INCLUSIVE_END_MINUS_1MS",
            "units":"BASE_ASSET_AND_USDT_QUOTE","earliest_publication":"UNKNOWN"}


    def executed_aggregates(self, instrument, *, start, end, remaining):
        """Read all public price/side aggregates in the exact half-open interval."""
        from .contracts import utc
        from .market import milliseconds
        from .specialists import TapeWindow, Trade

        if instrument.identity_status != 'EXCHANGE_VERIFIED':
            raise ContractError('EXECUTED_FLOW_IDENTITY_UNVERIFIED')
        lo, hi = (int(utc(stamp).timestamp()*1000) for stamp in (start,end))
        pending = [(a,min(a+3599999,hi)) for a in range(lo,hi,3599999)][::-1]
        receipts, trades = [], []
        previous = None
        while pending:
            if remaining() <= 0:
                raise ContractError('EXECUTED_FLOW_WINDOW_INCOMPLETE')
            a, b = pending.pop()
            if b-a == 1:
                # The API requires a nonzero inclusive start/end interval.
                stop = b
            else:
                stop = b-1
            query = {'symbol': instrument.native_symbol, 'limit': 1000, 'startTime': a, 'endTime': stop}
            response = self.http.request('binance_aggregate_trades', query=query)
            data = json_document(response.body)
            if not isinstance(data,list) or len(data)>1000:
                raise ContractError('EXECUTED_FLOW_SOURCE_SCHEMA')
            if len(data) == 1000:
                middle = (a+b)//2
                if middle <= a:
                    raise ContractError('EXECUTED_FLOW_WINDOW_INCOMPLETE')
                pending.extend(((middle,b),(a,middle)))
                continue
            receipts.append(response.receipt)
            for row in data:
                if (not isinstance(row,dict) or type(row.get('a')) is not int or type(row.get('m')) is not bool
                        or type(row.get('T')) is not int or not a <= row['T'] <= stop):
                    raise ContractError('EXECUTED_FLOW_SOURCE_SCHEMA')
                if row['T'] == b:
                    continue
                identifier = row['a']
                if previous is not None and identifier != previous+1:
                    raise ContractError('EXECUTED_FLOW_SEQUENCE_GAP')
                previous = identifier
                trades.append(Trade(str(identifier), milliseconds(row['T']), row['p'], row['q'],
                                    'SELL' if row['m'] else 'BUY'))
        if not receipts:
            raise ContractError('EXECUTED_FLOW_WINDOW_INCOMPLETE')
        received = max((row['received_at_utc'] for row in receipts), key=utc)
        source_hash = digest(str([row['response_sha256'] for row in receipts]).encode())
        return TapeWindow(instrument.native_symbol, instrument.venue, 'LINEAR_USDT_PERPETUAL',
                          start, end, received, received, source_hash, 'COMPLETE',
                          instrument.tick_size, tuple(trades), 'LIVE'), receipts
