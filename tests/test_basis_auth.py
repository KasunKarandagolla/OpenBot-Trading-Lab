"""Authenticated Basis transport uses a private key without persisting it."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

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
            self.assertNotIn('fixture-private-key', json.dumps(response.receipt))
            http.request('binance_inventory')
            self.assertNotIn('fixture-private-key', opener.requests[1].full_url)
            key.unlink()
            with self.assertRaisesRegex(ProviderError, 'BASIS_AUTH_CONFIGURATION_UNAVAILABLE'):
                http.request('basis', payload={'jsonrpc':'2.0','method':'initialize'})
            self.assertEqual(len(opener.requests), 2)

    def test_echoed_key_is_rejected(self):
        with patch.dict('os.environ', {'OPENBOT_BASIS_TOKEN':'fixture-private-key'}, clear=True):
            http = PublicHTTP(opener=Opener(b'fixture-private-key'))
            with self.assertRaisesRegex(ProviderError, 'BASIS_SECRET_IN_RESPONSE') as caught:
                http.request('basis', payload={'jsonrpc':'2.0','method':'initialize'})
            self.assertNotIn('fixture-private-key', str(caught.exception))


if __name__ == '__main__':
    unittest.main()
