"""Authenticated Basis transport uses a private key without persisting it."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from researcher.basis import BasisMCP, PROTOCOL

from researcher.transport import PublicHTTP, ProviderError


class Response:
    code = 200
    headers = {}
    def __init__(self, body=b'{}'):
        self.body = body
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def read(self, size): return self.body


class Opener:
    def __init__(self, body=b'{}'):
        self.body = body
        self.requests = []
    def open(self, request, timeout):
        self.requests.append(request)
        return Response(self.body)


class BasisAuth(unittest.TestCase):
    def test_private_pointer_used_only_for_basis_and_not_receipts(self):
        with tempfile.TemporaryDirectory() as tmp, patch('pathlib.Path.home', return_value=Path(tmp)), patch.dict('os.environ', {}, clear=True):
            key = Path(tmp) / 'key'
            key.write_text('fixture-private-key', encoding='utf-8')
            pointer = Path(tmp) / '.config/openbot-trading-lab/basis-key-path'
            pointer.parent.mkdir(parents=True)
            pointer.write_text(str(key), encoding='utf-8')
            opener = Opener()
            http = PublicHTTP(opener=opener)
            response = http.request('basis', payload={'jsonrpc':'2.0','method':'initialize'})
            parts = urlsplit(opener.requests[0].full_url)
            self.assertEqual((parts.scheme, parts.netloc, parts.path), ('https', 'www.basischarts.com', '/api/mcp'))
            self.assertEqual(parse_qs(parts.query), {'key':['fixture-private-key']})
            self.assertFalse(opener.requests[0].has_header('Authorization'))
            self.assertNotIn('fixture-private-key', json.dumps(response.receipt))
            http.request('binance_inventory')
            self.assertFalse(opener.requests[1].has_header('Authorization'))
            key.unlink()
            http.request('basis', payload={'jsonrpc':'2.0','method':'tools/list'})
            self.assertEqual(parse_qs(urlsplit(opener.requests[2].full_url).query), {'key':['fixture-private-key']})
            with self.assertRaisesRegex(ProviderError, 'BASIS_AUTH_CONFIGURATION_UNAVAILABLE'):
                PublicHTTP(opener=opener, basis_auth_required=True).request(
                    'basis', payload={'jsonrpc':'2.0','method':'initialize'})
            self.assertEqual(len(opener.requests), 3)

    def test_auth_required_blocks_missing_or_invalid_credentials_before_dispatch(self):
        opener = Opener()
        with tempfile.TemporaryDirectory() as tmp, patch('pathlib.Path.home', return_value=Path(tmp)):
            for credentials, reason in (({}, 'UNAVAILABLE'), ({'OPENBOT_BASIS_TOKEN':''}, 'INVALID')):
                with self.subTest(reason=reason), patch.dict('os.environ', credentials, clear=True):
                    transport = PublicHTTP(opener=opener, max_requests=1, basis_auth_required=True)
                    with self.assertRaisesRegex(ProviderError, 'BASIS_AUTH_CONFIGURATION_' + reason):
                        transport.request('basis', payload={'jsonrpc':'2.0','method':'initialize'})
                    self.assertEqual(transport.remaining, 1)
        self.assertFalse(opener.requests)

    def test_echoed_key_is_rejected(self):
        with patch.dict('os.environ', {'OPENBOT_BASIS_TOKEN':'fixture-private-key'}, clear=True):
            http = PublicHTTP(opener=Opener(b'fixture-private-key'))
            with self.assertRaisesRegex(ProviderError, 'BASIS_SECRET_IN_RESPONSE') as caught:
                http.request('basis', payload={'jsonrpc':'2.0','method':'initialize'})
            self.assertNotIn('fixture-private-key', str(caught.exception))

    def test_credential_rejection_renews_session_and_shared_limits_never_rotate(self):
        class Scripted(Opener):
            def __init__(self, code, *, after_session):
                super().__init__()
                self.code, self.after_session = code, after_session

            def open(self, request, timeout):
                self.requests.append(request)
                key = parse_qs(urlsplit(request.full_url).query)['key'][0]
                rpc = json.loads(request.data)
                first = key == 'fixture-primary-secret'
                operation = rpc['method']
                if first and operation == ('tools/call' if self.after_session else 'initialize'):
                    response = Response(request.full_url.encode())
                    response.code = self.code
                    response.headers = {'Retry-After':'40'} if self.code == 429 else {}
                    return response
                result = ({'protocolVersion':PROTOCOL,'capabilities':{'tools':{}}} if operation == 'initialize'
                          else {'tools':[{'name':'catalog_search','inputSchema':{'properties':{}},
                                          'annotations':{'readOnlyHint':True}}]} if operation == 'tools/list'
                          else {'structuredContent':{'ok':True}})
                body = b'' if operation.startswith('notifications/') else json.dumps(
                    {'jsonrpc':'2.0','id':rpc['id'],'result':result}).encode()
                response = Response(body)
                response.headers = {'Mcp-Session-Id':'first-session' if first else 'second-session'}
                return response

        case = {'OPENBOT_BASIS_TOKEN':'fixture-primary-secret'}
        with tempfile.TemporaryDirectory() as tmp:
            alternates = Path(tmp)/'alternate'
            alternates.write_text('https://www.basischarts.com/api/mcp?key=fixture-secondary-secret',encoding='utf-8')
            case['OPENBOT_BASIS_EXTRA_KEYS_PATH'] = str(alternates)
            for code, after in ((401,False),(401,True),(429,True),(403,False)):
                with self.subTest(code=code,after_session=after), patch.dict('os.environ',case,clear=True):
                    opener = Scripted(code,after_session=after)
                    http = PublicHTTP(opener=opener,basis_auth_required=True)
                    client = BasisMCP(http)
                    if code == 401:
                        client.connect()
                        self.assertEqual(client.call('catalog_search',{}),{'ok':True})
                        self.assertEqual(client.session,'second-session')
                        second_initialize = next(r for r in opener.requests if 'fixture-secondary-secret' in r.full_url)
                        self.assertIsNone(second_initialize.get_header('Mcp-session-id'))
                    else:
                        with self.assertRaisesRegex(ProviderError,f'HTTP_{code}') as caught:
                            client.connect()
                            client.call('catalog_search',{})
                        self.assertNotIn('fixture-secondary-secret', str(opener.requests))
                        self.assertTrue(all('fixture-primary-secret' in r.full_url for r in opener.requests))
                        if code == 429:
                            self.assertEqual(caught.exception.receipt['retry_after'], '40')
                    self.assertNotIn('fixture-primary-secret',json.dumps(http.receipts))
                    self.assertNotIn('fixture-secondary-secret',json.dumps(http.receipts))
                    self.assertTrue(all(r['quota_charged_units'] is None for r in http.receipts))


if __name__ == '__main__':
    unittest.main()
