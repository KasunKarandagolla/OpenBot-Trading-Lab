"""Bounded public HTTPS only. Default TLS/proxy trust is preserved."""
from collections import deque
from dataclasses import dataclass
from email.utils import format_datetime, parsedate_to_datetime
from datetime import timezone
import json
import time
import urllib.error
import urllib.request
from urllib.parse import parse_qsl, urlencode, urlsplit

from .contracts import ContractError, digest, now_utc, symbol

ENDPOINTS = {
    "basis": "https://www.basischarts.com/api/mcp",
    "binance_inventory": "https://fapi.binance.com/fapi/v1/exchangeInfo",
    "binance_ticker": "https://fapi.binance.com/fapi/v1/ticker/24hr",
    "binance_book": "https://fapi.binance.com/fapi/v1/ticker/bookTicker",
    "binance_premium": "https://fapi.binance.com/fapi/v1/premiumIndex",
    "binance_klines": "https://fapi.binance.com/fapi/v1/klines",
    "binance_depth": "https://fapi.binance.com/fapi/v1/depth",
    "binance_aggregate_trades": "https://fapi.binance.com/fapi/v1/aggTrades",
    "binance_oi_history": "https://fapi.binance.com/futures/data/openInterestHist",
}
MAX_BYTES = 2 * 1024 * 1024
TRANSIENT_RETRY_CODES = frozenset({'NETWORK_OR_TLS_FAILURE','HTTP_502','HTTP_503','HTTP_504'})
MAX_TRANSIENT_RETRY_WAIT_SECONDS = 5.0
MCP_READ_TOOLS = frozenset({"catalog_search", "catalog_describe", "market_candles",
                            "formula_evaluate", "screener_run"})
MCP_SPECIALIST_PROBES = frozenset({'orderflow_read','market_derivatives','market_relationships'})
# A production caller must name the exact operations it is allowed to use.
# The ordinary default is the same explicit denial as before.
MCP_LIVE_SPECIALISTS = MCP_SPECIALIST_PROBES


class ProviderError(ContractError):
    def __init__(self, code, receipt=None):
        super().__init__(code)
        self.receipt = receipt or {}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass
class Response:
    body: bytes
    headers: dict
    receipt: dict


def safe_retry_after(value):
    """Keep only valid HTTP delay/date syntax, never arbitrary header text."""
    if not isinstance(value, str) or len(value) > 128:
        return None
    value = value.strip()
    if value.isascii() and value.isdigit():
        return str(int(value))
    try:
        parsed = parsedate_to_datetime(value)
        return format_datetime(parsed.astimezone(timezone.utc), usegmt=True) if parsed.tzinfo else None
    except (ValueError, TypeError, OverflowError):
        return None


def bounded_retry_delay(error, attempt, *, max_wait=MAX_TRANSIENT_RETRY_WAIT_SECONDS, now=None):
    """Return a finite delay for a transient retry, or None when it must stop.

    Provider Retry-After values longer than the local wait cap are not shortened:
    the caller skips the retry instead of contacting the provider too early.
    Denials and rate limits are never retryable here.
    """
    if (not isinstance(error, ProviderError) or str(error) not in TRANSIENT_RETRY_CODES
            or type(attempt) is not int or not 1 <= attempt <= 8
            or type(max_wait) not in (int,float) or not 0 < max_wait <= 60):
        return None
    retry_after=safe_retry_after(error.receipt.get('retry_after'))
    if retry_after is not None:
        if retry_after.isascii() and retry_after.isdigit():
            delay=float(retry_after)
        else:
            try:
                from datetime import datetime
                parsed=parsedate_to_datetime(retry_after)
                current=now or datetime.now(timezone.utc)
                if current.tzinfo is None:return None
                delay=max(0.0,(parsed.astimezone(timezone.utc)-current.astimezone(timezone.utc)).total_seconds())
            except (ValueError,TypeError,OverflowError):
                return None
        return delay if delay <= max_wait else None
    return min(max_wait,0.25*(2**(attempt-1)))


class PublicHTTP:
    def __init__(self, *, max_requests=8, timeout=25, opener=None, specialist_qualification=False,
                 live_specialists=None,runtime_remaining=None, binance_weighted=False, basis_anonymous=False,
                 basis_auth_required=False):
        if (max_requests is not None and (type(max_requests) is not int or not 1 <= max_requests)) or not 1 <= timeout <= 35:
            raise ContractError("BOUNDED_HTTP_REQUIRED")
        if binance_weighted and (max_requests is not None or runtime_remaining is None):
            raise ContractError('BINANCE_WEIGHT_POLICY_REQUIRED')
        if basis_anonymous and basis_auth_required:
            raise ContractError('BASIS_AUTH_CONFIGURATION_INVALID')
        self.basis_anonymous = basis_anonymous
        self.basis_auth_required = basis_auth_required
        self._basis_keys = None
        self._basis_key_index = 0
        self.binance_weighted = binance_weighted
        self.binance_weight_limit = None
        self.binance_weight_log = deque()
        self.binance_reported_weight = None
        self.remaining = max_requests
        self.timeout = timeout
        self.runtime_remaining=runtime_remaining
        self.opener = opener or urllib.request.build_opener(NoRedirect())
        self.stopped = set()
        self.receipts = []
        self.specialist_qualification = specialist_qualification is True
        self.live_specialists = frozenset(live_specialists or ())
        if not self.live_specialists <= MCP_LIVE_SPECIALISTS:
            raise ContractError('PRODUCTION_SPECIALIST_SCOPE')

    def configure_binance_weights(self, limits):
        if not self.binance_weighted:
            return
        minute = [row.get('limit') for row in limits if isinstance(row, dict)
                  and row.get('rateLimitType') == 'REQUEST_WEIGHT'
                  and row.get('interval') == 'MINUTE' and row.get('intervalNum') == 1]
        if len(minute) == 1 and type(minute[0]) is int and minute[0] > 0:
            self.binance_weight_limit = minute[0]

    def _reserve_binance_weight(self, endpoint, query):
        # Public USDⓈ-M endpoint weights. Use the exchange's live one-minute
        # limit and shared-IP usage header when available. Our own sliding
        # window also counts attempts without a response.
        weights = {'binance_inventory': 1, 'binance_ticker': 40, 'binance_book': 5,
                   'binance_premium': 10, 'binance_depth': 5, 'binance_aggregate_trades': 20,
                   'binance_oi_history': 0}  # OI history also has a separate IP allowance.
        weight = (1 if query['limit'] < 100 else 2) if endpoint == 'binance_klines' else weights[endpoint]
        if self.binance_weight_limit is None and endpoint != 'binance_inventory':
            raise ProviderError('BINANCE_WEIGHT_LIMIT_UNVERIFIED', {'request_dispatched': False})
        if self.binance_weight_limit is not None and weight > self.binance_weight_limit:
            raise ProviderError('BINANCE_ENDPOINT_WEIGHT_EXCEEDS_LIMIT', {'request_dispatched': False})
        while True:
            now = time.monotonic()
            while self.binance_weight_log and now - self.binance_weight_log[0][0] >= 60:
                self.binance_weight_log.popleft()
            reported = self.binance_reported_weight
            recent = reported is not None and now - reported[0] < 60
            usage = sum(w for _, w, _ in self.binance_weight_log)
            if recent:
                usage = max(usage, reported[1] + sum(w for at, w, _ in self.binance_weight_log
                                                       if at > reported[0]))
            limit = self.binance_weight_limit
            # OI history also has a separate 5-minute IP constraint. A serialized
            # request per second leaves headroom below its documented burst limit.
            oi = next((at for at, _, route in reversed(self.binance_weight_log)
                       if route == 'binance_oi_history'), None) if endpoint == 'binance_oi_history' else None
            if (limit is None or usage + weight <= limit) and (oi is None or now-oi >= 1):
                self.binance_weight_log.append((now, weight, endpoint))
                return weight
            expiry = [at + 60 for at, _, _ in self.binance_weight_log]
            if recent:
                expiry.append(reported[0] + 60)
            if oi is not None:
                expiry.append(oi + 1)
            future = [at - now for at in expiry if at > now]
            delay = min(future, default=60)
            if delay + 1 >= self.runtime_remaining():
                raise ProviderError('BINANCE_WEIGHT_DEFERRED', {'request_dispatched': False})
            time.sleep(delay)

    def next_basis_credential(self):
        """Advance only after an explicit credential rejection, never a rate limit."""
        if not self._basis_keys or self._basis_key_index + 1 >= len(self._basis_keys):
            return False
        self._basis_key_index += 1
        self.stopped.discard('basis')
        return True

    def _basis_secrets(self):
        from .settings import basis_tokens
        keys = []
        for credential in basis_tokens(required=self.basis_auth_required):
            if '://' in credential:
                parts = urlsplit(credential)
                params = parse_qsl(parts.query, keep_blank_values=True)
                if (parts.scheme, parts.netloc, parts.path, parts.fragment) != (
                        'https', 'www.basischarts.com', '/api/mcp', '') or len(params) != 1 or params[0][0] != 'key':
                    raise ValueError('invalid keyed address')
                credential = params[0][1]
                if not credential or any(not 33 <= ord(c) <= 126 for c in credential):
                    raise ValueError('invalid credential')
            keys.append(credential)
        return tuple(dict.fromkeys(keys))

    def request(self, endpoint, *, payload=None, headers=None, query=None):
        if endpoint not in ENDPOINTS or endpoint in self.stopped:
            raise ProviderError("ROUTE_DISABLED")
        if self.remaining is None and endpoint != "basis" and not self.binance_weighted:
            raise ProviderError("BOUNDED_HTTP_REQUIRED")
        if self.remaining is not None and self.remaining <= 0:
            raise ProviderError("REQUEST_BUDGET_EXHAUSTED")
        if self.runtime_remaining is not None and self.runtime_remaining()<=0:
            raise ProviderError("RUN_ABSOLUTE_RUNTIME_LIMIT",{'request_dispatched':False})
        if (endpoint == "basis") != (payload is not None):
            raise ProviderError("PUBLIC_METHOD_REJECTED")
        if endpoint == "binance_klines":
            if (not isinstance(query, dict) or set(query) != {"symbol", "interval", "limit", "endTime"}
                    or query["interval"] not in {"15m", "1h", "4h"}
                    or type(query["limit"]) is not int or not 1 <= query["limit"] <= 300
                    or type(query["endTime"]) is not int or query["endTime"] <= 0):
                raise ProviderError("BOUNDED_KLINE_QUERY_REQUIRED")
            symbol(query["symbol"])
        elif endpoint == 'binance_aggregate_trades':
            if (not isinstance(query, dict) or set(query) != {'symbol', 'limit', 'startTime', 'endTime'}
                    or query['limit'] != 1000 or type(query['startTime']) is not int
                    or type(query['endTime']) is not int
                    or not 0 < query['endTime'] - query['startTime'] < 3600000):
                raise ProviderError('PUBLIC_QUERY_REJECTED')
            symbol(query['symbol'])
        elif endpoint == 'binance_depth':
            if not isinstance(query,dict) or set(query)!={'symbol','limit'} or type(query['limit']) is not int or query['limit']!=100:
                raise ProviderError('PUBLIC_QUERY_REJECTED')
            symbol(query['symbol'])
        elif endpoint == 'binance_oi_history':
            if (not isinstance(query,dict) or set(query)!={'symbol','period','limit'}
                    or query['period']!='5m' or type(query['limit']) is not int or query['limit']!=12):
                raise ProviderError('PUBLIC_QUERY_REJECTED')
            symbol(query['symbol'])
        elif query is not None:
            raise ProviderError("PUBLIC_QUERY_REJECTED")
        if endpoint == "basis":
            if (not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0"
                    or payload.get("method") not in {"initialize", "notifications/initialized", "tools/list", "tools/call"}):
                raise ProviderError("MCP_METHOD_NOT_ALLOWED")
            if payload["method"] == "tools/call":
                name=payload.get("params", {}).get("name")
                if self.live_specialists:
                    # An exact production scope takes precedence over the
                    # broader qualification probe switch. Ordinary read
                    # operations keep their pre-existing default so one client
                    # can still serve the same run.
                    if name not in MCP_READ_TOOLS and name not in self.live_specialists:
                        raise ProviderError("MCP_TOOL_NOT_ALLOWED")
                elif (name not in MCP_READ_TOOLS
                        and not (self.specialist_qualification and name in MCP_SPECIALIST_PROBES)):
                    raise ProviderError("MCP_TOOL_NOT_ALLOWED")
        allowed_headers = {"Accept", "Content-Type", "MCP-Protocol-Version", "Mcp-Session-Id"}
        if set(headers or {}) - allowed_headers:
            raise ProviderError("AUTH_OR_HEADER_REJECTED")
        data = json.dumps(payload, allow_nan=False).encode() if payload is not None else None
        url = ENDPOINTS[endpoint] + ("?" + urlencode(query) if query else "")
        secret = None
        if endpoint == 'basis' and not self.basis_anonymous:
            if self._basis_keys is None:
                try:
                    self._basis_keys = self._basis_secrets()
                except ContractError as error:
                    raise ProviderError(str(error), {'request_dispatched': False}) from None
                except ValueError:
                    raise ProviderError('BASIS_AUTH_CONFIGURATION_INVALID', {'request_dispatched': False}) from None
            if self._basis_keys:
                secret = self._basis_keys[self._basis_key_index]
                url += '?' + urlencode({'key': secret})
        req = urllib.request.Request(url, data=data, headers=headers or {},
                                     method="POST" if data is not None else "GET")
        weight = self._reserve_binance_weight(endpoint, query) if self.binance_weighted and endpoint.startswith("binance_") else None
        started_at_utc = now_utc()
        started = time.monotonic()
        try:
            timeout=self.timeout
            if self.runtime_remaining is not None:
                remaining=self.runtime_remaining()
                if remaining<=0:
                    raise ProviderError("RUN_ABSOLUTE_RUNTIME_LIMIT",{'request_dispatched':False})
                timeout=min(timeout,remaining)
            if self.remaining is not None:self.remaining-=1
            response = self.opener.open(req, timeout=timeout)
        except ProviderError:
            raise
        except urllib.error.HTTPError as error:
            response = error
        except (OSError, ValueError):
            response = None
        try:
            if response is None:
                raise OSError()
            with response:
                body = response.read(MAX_BYTES + 1)
                status = response.code
                private_headers = {k.lower(): v for k, v in response.headers.items()}
        except OSError:
            receipt = {"endpoint": ENDPOINTS[endpoint], "http_status": None,
                       "request_body_bytes":len(data) if data else 0,"request_url_bytes":len(url.encode()),
                       "received_at_utc": now_utc(), "local_request_started_at_utc": started_at_utc, "response_bytes": None,
                       "response_sha256": None, "elapsed_ms": round((time.monotonic() - started) * 1000),
                       "retry_after": None, "quota_charged_units": None}
            if weight is not None:
                receipt["binance_request_weight"] = weight
            self.receipts.append(receipt)
            raise ProviderError("NETWORK_OR_TLS_FAILURE", receipt) from None
        if secret:
            # A rejected request can echo its URL. Keep the classified denial
            # but never return that body or the private headers to a caller.
            representations = {value for key in self._basis_keys
                for value in (key, urlencode({'key': key})[4:], json.dumps(key)[1:-1])}
            if 200 <= status < 300 and any(value.encode() in body or any(
                    value in header for header in private_headers.values()) for value in representations):
                raise ProviderError('BASIS_SECRET_IN_RESPONSE')
        retry_after = safe_retry_after(private_headers.get("retry-after"))
        receipt = {"endpoint": ENDPOINTS[endpoint], "http_status": status,
                   "request_body_bytes":len(data) if data else 0,"request_url_bytes":len(url.encode()),
                   "received_at_utc": now_utc(), "local_request_started_at_utc": started_at_utc, "response_bytes": len(body),
                   "response_sha256": digest(body),
                   "elapsed_ms": round((time.monotonic() - started) * 1000),
                   "retry_after": retry_after,
                   "quota_charged_units": None}
        if query:
            receipt["requested_query"] = dict(query)
        used = private_headers.get("x-mbx-used-weight-1m")
        receipt["binance_used_weight_1m"] = int(used) if used and used.isascii() and used.isdigit() else None
        if weight is not None:
            receipt['binance_request_weight'] = weight
            if receipt['binance_used_weight_1m'] is not None:
                self.binance_reported_weight = (time.monotonic(), receipt['binance_used_weight_1m'])
        self.receipts.append(receipt)
        if len(body) > MAX_BYTES:
            raise ProviderError("RESPONSE_SIZE_LIMIT", receipt)
        if status in {403, 418, 429, 451} or (endpoint == 'basis' and status == 401):
            self.stopped.add(endpoint)
            if endpoint.startswith("binance_"):
                self.stopped.update(e for e in ENDPOINTS if e.startswith("binance_"))
        if not 200 <= status < 300:
            raise ProviderError(f"HTTP_{status}", receipt)
        return Response(body, private_headers, receipt)
