"""Live official public API on the operator's authorized, ordinary host.

One bounded transport; no auth, redirects, alternate hosts or route recovery.
Only current aggregate data and selected histories under the physical I/O budget.
"""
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
        self.clock=clock;self.cache={};self.cache_hits=0

    @property
    def receipts(self):return self.http.receipts

    def request(self,endpoint,*,query=None):
        key=(endpoint,tuple(sorted((query or {}).items())))
        now=self.clock()
        ttl=300 if endpoint=="binance_inventory" else 10 if query is None else 60
        if key in self.cache and now-self.cache[key][0]<ttl:
            self.cache_hits+=1;return self.cache[key][1]
        response=self.http.request(endpoint,**({"query":query} if query else {}))
        self.cache[key]=(self.clock(),response)
        return response


class OfficialResearchAPI:
    def __init__(self,http=None,*,access_denial=None,max_sample_symbols=5,max_sample_calls=10,
                 retry_sleeper=None):
        # A fresh authorized host probes its normal official route. Existing
        # recorded denials can still be supplied; never clear one within a run.
        if (type(max_sample_symbols) is not int or not 1<=max_sample_symbols<=80
                or type(max_sample_calls) is not int or not 1<=max_sample_calls<=80):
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
        if len(names)>self.max_sample_symbols or self.sample_calls>=self.max_sample_calls:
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
            if self.sample_calls>=self.max_sample_calls or not self._wait_to_retry(delay):
                raise
            self.sample_calls+=1
            response=self.http.request('binance_klines',query=query)
            response.receipt['selected_history_recovery_of']=error.receipt.get('response_sha256')
            response.receipt['selected_history_recovery_reason']=str(error)
            response.receipt['selected_history_recovery_wait_seconds']=delay
        data=parse_klines(json_document(response.body),native_symbol=instrument.native_symbol,
            timeframe=timeframe,cutoff=cutoff,receipt=response.receipt,requested_bars=bars)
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
