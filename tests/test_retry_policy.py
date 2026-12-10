"""Deterministic bounded retry policy checks; no provider network calls."""
from datetime import datetime, timezone
from decimal import Decimal
import json
import unittest
from unittest.mock import patch

from researcher.binance import OfficialResearchAPI
from researcher.contracts import ContractError, Instrument
from researcher.transport import ProviderError, Response, bounded_retry_delay


def verified_instrument():
    return Instrument('BTCUSDT','BINANCE_USDM',quote='USDT',settlement='USDT',
        contract_type='PERPETUAL',tick_size=Decimal('0.1'),quantity_rules={'step_size':'0.001'},
        metadata_hash='a'*64,identity_status='EXCHANGE_VERIFIED',trading_status='TRADING',
        underlying_class='CRYPTO',source_id='FIXTURE',captured_at_utc='2026-12-08T00:00:00Z')


class RetryPolicy(unittest.TestCase):
    def test_transient_delays_are_bounded_and_rate_limits_are_never_retryable(self):
        self.assertEqual(bounded_retry_delay(ProviderError('NETWORK_OR_TLS_FAILURE'),1),0.25)
        self.assertEqual(bounded_retry_delay(ProviderError('HTTP_504'),2),0.5)
        self.assertEqual(bounded_retry_delay(ProviderError('HTTP_503',{'retry_after':'2'}),1),2.0)
        now=datetime(2026,12,8,12,0,0,tzinfo=timezone.utc)
        dated=ProviderError('HTTP_503',{'retry_after':'Tue, 08 Dec 2026 12:00:02 GMT'})
        self.assertEqual(bounded_retry_delay(dated,1,now=now),2.0)
        self.assertIsNone(bounded_retry_delay(ProviderError('HTTP_503',{'retry_after':'60'}),1))
        self.assertIsNone(bounded_retry_delay(ProviderError('HTTP_429',{'retry_after':'1'}),1))
        self.assertIsNone(bounded_retry_delay(ProviderError('HTTP_403'),1))

    def test_klines_retries_the_same_closed_query_after_retry_after(self):
        end=int(datetime(2026,12,8,tzinfo=timezone.utc).timestamp()*1000)
        body=json.dumps([[end-3600000,"100","102","99","101","10",end-1,"1010",10,"4","404","0"]]).encode()
        class ScriptedHTTP:
            receipts=[]
            def __init__(self):
                self.calls=[]
                self.results=[ProviderError('HTTP_503',{'retry_after':'2','response_sha256':'a'*64}),
                    Response(body,{}, {'received_at_utc':'2026-12-08T00:00:02Z','response_sha256':'b'*64})]
            def request(self,endpoint,**kwargs):
                self.calls.append((endpoint,kwargs))
                result=self.results.pop(0)
                if isinstance(result,Exception):raise result
                return result
        http=ScriptedHTTP();sleeps=[]
        api=OfficialResearchAPI(http=http,retry_sleeper=sleeps.append)
        bars,metadata=api.klines(verified_instrument(),timeframe='1h',
            cutoff='2026-12-08T00:00:00Z',bars=10)
        self.assertEqual(len(bars),1)
        self.assertEqual(metadata['returned_start_utc'],'2026-12-07T23:00:00+00:00')
        self.assertEqual(metadata['returned_end_utc'],'2026-12-08T00:00:00+00:00')
        self.assertEqual(len(http.calls),2)
        self.assertEqual(http.calls[0],http.calls[1])
        self.assertEqual(sleeps,[2.0])
        self.assertEqual(metadata['receipt']['selected_history_recovery_wait_seconds'],2.0)

    def test_rate_limit_and_over_cap_retry_after_stop_without_second_request(self):
        class ScriptedHTTP:
            receipts=[]
            def __init__(self,error):self.error=error;self.calls=[]
            def request(self,endpoint,**kwargs):
                self.calls.append((endpoint,kwargs));raise self.error
        for error in (ProviderError('HTTP_429',{'retry_after':'1'}),
                      ProviderError('HTTP_503',{'retry_after':'60'})):
            with self.subTest(error=str(error)):
                http=ScriptedHTTP(error);sleeps=[]
                api=OfficialResearchAPI(http=http,retry_sleeper=sleeps.append)
                with self.assertRaises(ContractError), patch('researcher.binance.parse_klines',return_value=[]):
                    api.klines(verified_instrument(),timeframe='1h',cutoff='2026-12-08T00:00:00Z',bars=10)
                self.assertEqual(len(http.calls),1)
                self.assertEqual(sleeps,[])


if __name__ == '__main__':
    unittest.main()
