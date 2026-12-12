"""Authenticated Basis transport uses a private key without persisting it."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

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
            self.assertEqual(parts.query, '')
            self.assertEqual(opener.requests[0].unredirected_hdrs['Authorization'], 'Bearer fixture-private-key')
            self.assertNotIn('fixture-private-key', json.dumps(response.receipt))
            http.request('binance_inventory')
            self.assertFalse(opener.requests[1].has_header('Authorization'))
            key.unlink()
            http.request('basis', payload={'jsonrpc':'2.0','method':'tools/list'})
            self.assertEqual(opener.requests[2].unredirected_hdrs['Authorization'], 'Bearer fixture-private-key')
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


if __name__ == '__main__':
    unittest.main()
