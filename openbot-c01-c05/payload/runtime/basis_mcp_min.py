"""Minimal anonymous Basis MCP client — V1.2 (stdlib only).

Streamable HTTP MCP (JSON-RPC 2.0) over:
  POST https://www.basischarts.com/api/mcp
  initialize -> notifications/initialized -> tools/list -> tools/call

No credentials, no API key, no redirects. Bounded attempt counter and hard-stop
on HTTP 401/403/418/429/451 or network failure. Anonymous success does not
establish permanent entitlement or unlimited quota.
"""
import json
import urllib.error
import urllib.request

ENDPOINT = "https://www.basischarts.com/api/mcp"
PROTOCOL = "2025-03-26"
MAX_BYTES = 2 * 1024 * 1024


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class BasisAnonymous:
    def __init__(self, max_requests=15, timeout=25):
        if type(max_requests) is not int or not 1 <= max_requests or not 1 <= timeout <= 35:
            raise ValueError("BOUNDED_CLIENT_REQUIRED")
        self.max_requests = max_requests
        self.timeout = timeout
        self.opener = urllib.request.build_opener(_NoRedirect())
        self.session = None
        self.counter = 0
        self.initialized = False
        self.attempts = 0
        self.stopped = False

    def _rpc(self, method, params, notification=False):
        if self.stopped:
            raise RuntimeError("ROUTE_STOPPED_AFTER_DENIAL")
        if self.attempts >= self.max_requests:
            raise RuntimeError("REQUEST_BUDGET_EXHAUSTED")
        self.counter += 1
        payload = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notification:
            payload["id"] = self.counter
        headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        if self.initialized:
            headers["MCP-Protocol-Version"] = PROTOCOL
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        req = urllib.request.Request(
            ENDPOINT, data=json.dumps(payload).encode(), headers=headers, method="POST"
        )
        self.attempts += 1
        try:
            with self.opener.open(req, timeout=self.timeout) as resp:
                body = resp.read(MAX_BYTES + 1)
                status = resp.code
                if method == "initialize":
                    self.session = resp.headers.get("mcp-session-id")
        except urllib.error.HTTPError as e:
            body = e.read(MAX_BYTES + 1) if e.fp else b""
            status = e.code
            if status in (401, 403, 418, 429, 451):
                self.stopped = True
            raise RuntimeError(f"HTTP_{status}") from None
        except OSError:
            self.stopped = True
            raise RuntimeError("NETWORK_OR_TLS_FAILURE") from None
        if len(body) > MAX_BYTES:
            raise RuntimeError("RESPONSE_SIZE_LIMIT")
        if not 200 <= status < 300:
            if status in (401, 403, 418, 429, 451):
                self.stopped = True
            raise RuntimeError(f"HTTP_{status}")
        if notification:
            return {}
        return self._result(body)

    def _result(self, body):
        text = body.decode("utf-8")
        if text.lstrip().startswith(("event:", "data:", ":")):
            msgs = []
            for block in text.replace("\r\n", "\n").split("\n\n"):
                data = "\n".join(l[5:].lstrip() for l in block.splitlines() if l.startswith("data:"))
                if data:
                    msgs.append(json.loads(data))
            matches = [m for m in msgs if isinstance(m, dict) and m.get("id") == self.counter]
            if len(matches) != 1:
                raise RuntimeError("MCP_SSE_ID_MISMATCH")
            env = matches[0]
        else:
            env = json.loads(text)
        if env.get("id") != self.counter or "error" in env or "result" not in env:
            raise RuntimeError("MCP_RPC_ERROR")
        result = env["result"]
        if isinstance(result, dict) and result.get("isError"):
            blocks = result.get("content") or []
            if any(isinstance(b, dict) and "Try again in about a minute" in str(b.get("text", "")) for b in blocks):
                self.stopped = True
                raise RuntimeError("PROVIDER_BUSY_COOLDOWN")
            raise RuntimeError("MCP_TOOL_ERROR")
        return result

    def connect(self):
        result = self._rpc(
            "initialize",
            {
                "protocolVersion": PROTOCOL,
                "capabilities": {},
                "clientInfo": {"name": "openbot-comp01-basis", "version": "1.2.0"},
            },
        )
        if result.get("protocolVersion") != PROTOCOL:
            raise RuntimeError("MCP_PROTOCOL_OR_CAPABILITY")
        self.initialized = True
        self._rpc("notifications/initialized", {}, notification=True)
        tools = {}
        cursor = None
        for _ in range(3):
            listed = self._rpc("tools/list", {"cursor": cursor} if cursor else {})
            for t in listed.get("tools") or []:
                if isinstance(t, dict) and isinstance(t.get("name"), str):
                    tools[t["name"]] = t
            cursor = listed.get("nextCursor")
            if not cursor:
                break
        return tools

    def call(self, name, arguments):
        if not self.initialized:
            raise RuntimeError("NOT_CONNECTED")
        result = self._rpc("tools/call", {"name": name, "arguments": arguments})
        if isinstance(result.get("structuredContent"), dict):
            value = result["structuredContent"]
        else:
            texts = [
                b.get("text", "")
                for b in (result.get("content") or [])
                if isinstance(b, dict) and b.get("type") == "text"
            ]
            parsed = []
            for tx in texts:
                try:
                    v = json.loads(tx)
                except Exception:
                    continue
                if isinstance(v, dict):
                    parsed.append(v)
            if len(parsed) != 1:
                raise RuntimeError("MCP_DATA_OBJECT_REQUIRED")
            value = parsed[0]
        if isinstance(value, dict) and (value.get("error") or value.get("isError")):
            raise RuntimeError("MCP_TOOL_ERROR")
        return value
