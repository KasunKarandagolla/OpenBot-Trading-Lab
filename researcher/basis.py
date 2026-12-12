"""Actual Streamable HTTP MCP client, deliberately limited to research reads."""
import json
import time
from decimal import Decimal
from .contracts import ContractError, symbol
from .transport import MCP_READ_TOOLS, MCP_SPECIALIST_PROBES, ProviderError, PublicHTTP

READ_TOOLS = MCP_READ_TOOLS
PROTOCOL = "2025-03-26"


def parse_json(body):
    def reject_constant(_):
        raise ProviderError("NONSTANDARD_JSON_NUMBER")
    try:
        return json.loads(body, parse_float=Decimal, parse_constant=reject_constant)
    except (ValueError, UnicodeError):
        raise ProviderError("MALFORMED_JSON") from None


def rpc_result(body, request_id):
    # Accept JSON and the data events of Streamable HTTP SSE. Never follow links.
    try:
        text = body.decode("utf-8")
    except UnicodeError:
        raise ProviderError("MALFORMED_JSON") from None
    if text.lstrip().startswith(("event:", "data:", ":")):
        messages = []
        for block in text.replace("\r\n", "\n").split("\n\n"):
            data = "\n".join(line[5:].lstrip() for line in block.splitlines() if line.startswith("data:"))
            if data:
                messages.append(parse_json(data))
        matches = [x for x in messages if isinstance(x, dict) and x.get("id") == request_id]
        if len(matches) != 1:
            raise ProviderError("MCP_SSE_ID_MISMATCH")
        envelope = matches[0]
    else:
        envelope = parse_json(body)
    if (not isinstance(envelope, dict) or envelope.get("jsonrpc") != "2.0"
            or envelope.get("id") != request_id):
        raise ProviderError("MCP_ENVELOPE_MISMATCH")
    if "error" in envelope or "result" not in envelope:
        raise ProviderError("MCP_RPC_ERROR")
    result = envelope["result"]
    if isinstance(result,dict) and result.get('isError'):
        blocks=result.get('content',[])
        if isinstance(blocks,list) and any(isinstance(b,dict) and isinstance(b.get('text'),str)
                and b['text'].startswith('Basis is reading a lot of exchange data right now, so this exchange read is waiting.')
                and 'Try again in about a minute.' in b['text'] for b in blocks):
            raise ProviderError('PROVIDER_BUSY_COOLDOWN')
    if not isinstance(result, dict) or result.get("isError"):
        raise ProviderError("MCP_TOOL_ERROR")
    return result


def tool_object(result):
    if result.get("isError"):
        raise ProviderError("MCP_TOOL_ERROR")
    if isinstance(result.get("structuredContent"), dict):
        value = result["structuredContent"]
    else:
        values = []
        blocks = result.get("content", [])
        if not isinstance(blocks, list) or any(not isinstance(b, dict) for b in blocks):
            raise ProviderError("MCP_CONTENT_SCHEMA")
        for block in blocks:
            if block.get("type") != "text":
                continue
            try:
                candidate = parse_json(block.get("text", ""))
            except ProviderError:
                continue
            if isinstance(candidate, dict):
                values.append(candidate)
        if len(values) != 1:
            raise ProviderError("MCP_DATA_OBJECT_REQUIRED")
        value = values[0]
    if value.get("error") or value.get("isError"):
        raise ProviderError("MCP_TOOL_ERROR")
    return value


class BasisMCP:
    def __init__(self, http=None, *, qualification=False, session4=False, session5=False, session6a=False,
                 specialist_qualification=False, live_specialists=None):
        if specialist_qualification and not qualification:
            raise ContractError('SPECIALIST_QUALIFICATION_REQUIRED')
        self.specialist_qualification = specialist_qualification is True
        self.live_specialists = frozenset(live_specialists or ())
        if not self.live_specialists <= MCP_SPECIALIST_PROBES:
            raise ContractError('PRODUCTION_SPECIALIST_SCOPE')
        self.http = http or PublicHTTP(max_requests=None, specialist_qualification=self.specialist_qualification,
                                       live_specialists=self.live_specialists)
        self.session = None
        self.counter = 0
        self.tools = {}
        self.initialized = False
        self.qualification = qualification
        self.session4 = session4
        self.session5 = session5
        self.session6a = session6a
        self.blocked_reason = None
        self.blocked_receipt = None
        self.cooldown_until = None

    def _rpc(self, method, params, *, notification=False):
        self.counter += 1
        payload = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notification:
            payload["id"] = self.counter
        headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        if self.initialized:
            headers["MCP-Protocol-Version"] = PROTOCOL
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        response = self.http.request("basis", payload=payload, headers=headers)
        if method == "initialize":
            self.session = response.headers.get("mcp-session-id")
        if notification:
            if response.body:
                raise ProviderError("MCP_NOTIFICATION_BODY_UNEXPECTED")
            return {}
        try:
            if response.receipt.get('http_status')==202 and not response.body:
                raise ProviderError('PROVIDER_PENDING_EMPTY_202')
            return rpc_result(response.body, self.counter)
        except ProviderError as error:
            receipt=dict(response.receipt)
            if str(error)=='PROVIDER_BUSY_COOLDOWN':
                # Advisory is from the tool payload, not an HTTP Retry-After.
                receipt['provider_advised_wait_seconds']=60
                self.blocked_reason='PROVIDER_BUSY_COOLDOWN';self.blocked_receipt=receipt
                self.cooldown_until=time.monotonic()+60
            raise ProviderError(str(error),receipt) from None

    def resume_after_cooldown(self,*,max_wait=60):
        """One explicitly budgeted caller may resume the same lawful session.

        Denials/429 are never cleared. The provider's full advised delay must
        elapse; resumption is not a new session or a silent replay.
        """
        if self.blocked_reason!='PROVIDER_BUSY_COOLDOWN' or self.cooldown_until is None:return False
        delay=max(0,self.cooldown_until-time.monotonic())
        if delay>max_wait:return False
        if delay:time.sleep(delay)
        self.blocked_reason=None;self.blocked_receipt=None;self.cooldown_until=None
        return True

    def _next_credential(self, error):
        if str(error) != 'HTTP_401' or not getattr(self.http, 'next_basis_credential', lambda: False)():
            return False
        self.session = None
        self.initialized = False
        self.tools.clear()
        return True

    def connect(self):
        while True:
            try:
                return self._connect()
            except ProviderError as error:
                if not self._next_credential(error):
                    raise

    def _connect(self):
        result = self._rpc("initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
                    "clientInfo": {"name": "openbot-readonly-research", "version": "0.1.0"}})
        if result.get("protocolVersion") != PROTOCOL or "tools" not in result.get("capabilities", {}):
            raise ProviderError("MCP_PROTOCOL_OR_CAPABILITY")
        self.initialized = True
        self._rpc("notifications/initialized", {}, notification=True)
        cursor = None
        for _ in range(3):
            result = self._rpc("tools/list", {"cursor": cursor} if cursor else {})
            listed = result.get("tools")
            if not isinstance(listed, list):
                raise ProviderError("MCP_TOOLS_SCHEMA")
            for tool in listed:
                if (not isinstance(tool, dict) or not isinstance(tool.get("name"), str)
                        or not isinstance(tool.get("inputSchema"), dict)
                        or not isinstance(tool.get("annotations", {}), dict)):
                    raise ProviderError("MCP_TOOLS_SCHEMA")
                if tool["name"] in READ_TOOLS or (self.specialist_qualification and tool['name'] in MCP_SPECIALIST_PROBES) \
                        or tool['name'] in self.live_specialists:
                    if tool.get("annotations", {}).get("readOnlyHint") is not True:
                        raise ProviderError("READ_ONLY_ANNOTATION_CHANGED")
                    self.tools[tool["name"]] = tool
            cursor = result.get("nextCursor")
            if not cursor:
                return self.tools
            if not isinstance(cursor, str):
                raise ProviderError("MCP_CURSOR_SCHEMA")
        raise ProviderError("TOOLS_LIST_PAGINATION_LIMIT")

    def explore(self, name, arguments):
        if name not in {'formula_evaluate', 'screener_run'}:
            raise ContractError('RESEARCH_OPERATION_UNAUTHORIZED')
        return self.call(name, arguments, exploratory=True)

    def call(self, name, arguments, *, exploratory=False):
        if self.blocked_reason:
            raise ProviderError(self.blocked_reason,self.blocked_receipt)
        allowed=(name in READ_TOOLS
                 or (self.specialist_qualification and name in MCP_SPECIALIST_PROBES)
                 or name in self.live_specialists)
        if not self.initialized or not allowed or name not in self.tools:
            raise ProviderError("RESEARCH_TOOL_NOT_ALLOWED")
        schema = self.tools[name]["inputSchema"]
        if not exploratory and (self.session5 or self.session6a) and name=='formula_evaluate' and 'ref' not in arguments:
            raise ContractError('TARGETED_BOUNDED_REF_REQUIRED')
        if set(arguments) - set(schema.get("properties", {})) or not set(schema.get("required", [])) <= set(arguments):
            raise ContractError("TOOL_ARGUMENT_SCHEMA")
        if name in MCP_SPECIALIST_PROBES:
            if self.live_specialists:
                self._validate_live_specialist(name,arguments)
            else:
                self._validate_specialist_probe(name,arguments)
        if exploratory:
            if (name not in {'formula_evaluate', 'screener_run'} or 'ref' in arguments
                    or arguments.get('timeframe') not in {'4h', '1h', '15m'}):
                raise ContractError('FORMULA_SCOPE_REQUIRED')
            for field, value in arguments.items():
                allowed_values = schema['properties'][field].get('enum')
                if allowed_values is not None and value not in allowed_values:
                    raise ContractError('TOOL_ARGUMENT_SCHEMA')
        elif name in {"formula_evaluate", "screener_run"}:
            if not self.qualification:
                raise ContractError("UNQUALIFIED_OPERATION_USE_EXPLICIT_PROBE")
            from .settings import load_config
            specs = load_config()
            registered = {s["expression"] for s in specs["qualification_formulas"].values()}
            registered.add(specs["qualification_failure_expression"])
            if self.session4:
                from .precursors import FEATURES
                registered.update(f.expression for f in FEATURES.values())
            if self.session5:
                from .core import EXPRESSIONS
                registered.update(EXPRESSIONS)
                from .remote_structure import EXPRESSIONS as structure_expressions
                registered.update(structure_expressions)
            if self.session6a:
                from .pack_contracts import SCREEN_HISTORY_WITNESS, registered as registered_6a
                if name == 'screener_run' and len(arguments.get('manualSymbols', ())) == 1:
                    registered.add(SCREEN_HISTORY_WITNESS)
            else:
                registered_6a = lambda expression: False
            expressions = ([arguments["expression"]] if name == "formula_evaluate" else
                           [r.get("left", {}).get("expression") for r in arguments.get("rules", [])])
            from .remote_structure import registered as registered_structure
            if not expressions or any(e not in registered and not registered_6a(e) and not (self.session5 and registered_structure(e)) for e in expressions):
                raise ContractError("UNREGISTERED_FORMULA")
        if name in {"market_candles", "formula_evaluate", "screener_run"}:
            if name != "formula_evaluate" or "ref" not in arguments:
                if arguments.get("exchange") != "binance" or arguments.get("market") != "futures":
                    raise ContractError("EXPLICIT_SOURCE_REQUIRED")
            if "symbol" in arguments:
                symbol(arguments["symbol"])
            if "bars" in arguments and (type(arguments["bars"]) is not int or not 1 <= arguments["bars"] <= (300 if (self.session4 or self.session5 or self.session6a) and self.qualification else 65)):
                raise ContractError("TARGETED_HISTORY_LIMIT")
            if name == "formula_evaluate" and arguments.get("includeForming") is not False:
                raise ContractError("CLOSED_FORMULA_REQUIRED")
            if name == "screener_run":
                if (arguments.get("universeSize") not in {20, 50} or arguments.get("quote") != "USDT"
                        or arguments.get("lookback") not in ({300, 500, 1000, 1500} if exploratory else {300})
                        or arguments.get("limit") != 60):
                    raise ContractError("BOUNDED_SCREEN_PROBE_REQUIRED")
                names = arguments.get("manualSymbols", [])
                if not 1 <= len(names) <= 50 or len(set(names)) != len(names):
                    raise ContractError("EXPLICIT_BOUNDED_PARTITION_REQUIRED")
                for native in names:
                    symbol(native)
        try:
            result = self._rpc("tools/call", {"name": name, "arguments": arguments})
        except ProviderError as error:
            if not self._next_credential(error):
                raise
            self.connect()
            return self.call(name, arguments, exploratory=exploratory)
        return tool_object(result)

    def _validate_specialist_probe(self,name,args):
        """Explicit bounded research probes; never a production activation."""
        if not self.qualification or not self.specialist_qualification:
            raise ContractError('SPECIALIST_QUALIFICATION_REQUIRED')
        self._validate_specialist_shape(name,args)

    def _validate_live_specialist(self,name,args):
        """A named production scope reuses the same bounded request shapes."""
        if name not in self.live_specialists:
            raise ContractError('PRODUCTION_SPECIALIST_SCOPE')
        self._validate_specialist_shape(name,args)

    def _validate_specialist_shape(self,name,args):
        if args.get('exchange')!='binance' or args.get('market')!='futures':
            raise ContractError('EXPLICIT_SOURCE_REQUIRED')
        if name=='orderflow_read':
            if (set(args)!={'symbol','exchange','market','timeframe','candleTime','levels','includeSignals'}
                    or args['timeframe'] not in {'1m','5m','15m','1h'}
                    or type(args['candleTime']) is not int or args['candleTime']<=0
                    or type(args['levels']) is not int or not 1<=args['levels']<=40
                    or args['includeSignals'] is not False):
                raise ContractError('BOUNDED_SPECIALIST_PROBE_REQUIRED')
            symbol(args['symbol'])
        elif name=='market_derivatives':
            if set(args)!={'symbol','exchange','market','timeframe'} or args['timeframe'] not in {'15m','1h','4h'}:
                raise ContractError('BOUNDED_SPECIALIST_PROBE_REQUIRED')
            symbol(args['symbol'])
        elif name=='market_relationships':
            if (set(args)!={'symbols','benchmark','exchange','market','timeframe','bars','rollingWindow'}
                    or not isinstance(args['symbols'],list) or not 2<=len(args['symbols'])<=10
                    or any(not isinstance(n,str) for n in args['symbols'])
                    or len(set(args['symbols']))!=len(args['symbols']) or args['benchmark'] not in args['symbols']
                    or args['timeframe'] not in {'15m','1h','4h'}
                    or type(args['bars']) is not int or not 3<=args['bars']<=300
                    or type(args['rollingWindow']) is not int or not 2<=args['rollingWindow']<=args['bars']):
                raise ContractError('BOUNDED_SPECIALIST_PROBE_REQUIRED')
            for native in args['symbols']:symbol(native)
