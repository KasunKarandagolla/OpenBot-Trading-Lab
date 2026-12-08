import unittest
import json
from pathlib import Path
from unittest.mock import Mock

from researcher.basis import BasisMCP
from researcher.contracts import ContractError
from researcher.transport import ProviderError, PublicHTTP


def orderflow():
    return {'symbol':'BTCUSDT','exchange':'binance','market':'futures',
        'timeframe':'1m','candleTime':1796456340,'levels':40,'includeSignals':False}


def configured(name,args,*,enabled=True):
    c=BasisMCP(qualification=True,specialist_qualification=enabled)
    c.initialized=True
    c.tools[name]={'inputSchema':{'properties':{k:{} for k in args},'required':[]}}
    c._rpc=Mock(return_value={'structuredContent':{'synthetic':True}})
    return c


class SpecialistProbeTests(unittest.TestCase):
    def test_ordinary_client_and_transport_do_not_enable_specialist_tools(self):
        c=configured('orderflow_read',orderflow(),enabled=False)
        with self.assertRaisesRegex(ProviderError,'RESEARCH_TOOL_NOT_ALLOWED'):
            c.call('orderflow_read',orderflow())
        with self.assertRaisesRegex(ProviderError,'MCP_TOOL_NOT_ALLOWED'):
            PublicHTTP().request('basis',payload={'jsonrpc':'2.0','method':'tools/call',
                'params':{'name':'orderflow_read','arguments':orderflow()}})
        c._rpc.assert_not_called()

    def test_explicit_bounded_probes_accept_only_read_only_shapes(self):
        retained=json.loads((Path(__file__).parent/'fixtures/track_b_specialist_schemas.json').read_text(encoding='utf8'))
        schemas={tool['name']:tool for tool in retained['tools']}
        probes=[('orderflow_read',orderflow()),
            ('market_derivatives',{'symbol':'BTCUSDT','exchange':'binance','market':'futures','timeframe':'1h'}),
            ('market_relationships',{'symbols':['BTCUSDT','ETHUSDT'],'benchmark':'BTCUSDT',
                'exchange':'binance','market':'futures','timeframe':'1h','bars':100,'rollingWindow':20})]
        for name,args in probes:
            with self.subTest(name=name):
                c=configured(name,args)
                self.assertIs(schemas[name]['annotations']['readOnlyHint'],True)
                c.tools[name]=schemas[name]
                self.assertEqual(c.call(name,args),{'synthetic':True})
                self.assertEqual(c._rpc.call_count,1)

    def test_unbounded_or_wrong_scope_never_dispatches(self):
        for change in ({'levels':41},{'includeSignals':True},{'market':'spot'},
                       {'candleTime':True},{'timeframe':'1w'}):
            args={**orderflow(),**change};c=configured('orderflow_read',args)
            with self.assertRaises(ContractError):c.call('orderflow_read',args)
            c._rpc.assert_not_called()
        with self.assertRaisesRegex(ContractError,'SPECIALIST_QUALIFICATION_REQUIRED'):
            BasisMCP(specialist_qualification=True)

    def test_named_production_scope_is_exact_and_still_bounded(self):
        with self.assertRaisesRegex(ContractError,'PRODUCTION_SPECIALIST_SCOPE'):
            PublicHTTP(live_specialists={'unknown_tool'})
        with self.assertRaisesRegex(ContractError,'PRODUCTION_SPECIALIST_SCOPE'):
            BasisMCP(live_specialists={'unknown_tool'})
        http=PublicHTTP(live_specialists={'orderflow_read'})
        c=BasisMCP(qualification=True,live_specialists={'orderflow_read'},http=http)
        c.initialized=True
        c.tools['orderflow_read']={'inputSchema':{'properties':{k:{} for k in orderflow()},'required':[]}}
        c._rpc=Mock(return_value={'structuredContent':{'synthetic':True}})
        self.assertEqual(c.call('orderflow_read',orderflow()),{'synthetic':True})
        with self.assertRaisesRegex(ProviderError,'RESEARCH_TOOL_NOT_ALLOWED'):
            c.call('market_derivatives',{'symbol':'BTCUSDT','exchange':'binance',
                                         'market':'futures','timeframe':'1h'})
        self.assertEqual(c._rpc.call_count,1)
        with self.assertRaisesRegex(ContractError,'BOUNDED_SPECIALIST_PROBE_REQUIRED'):
            c.call('orderflow_read',{**orderflow(),'levels':41})
        # If a caller also leaves the broader qualification probe switch on,
        # the named production scope still wins and rejects other probes.
        dual=PublicHTTP(specialist_qualification=True,live_specialists={'orderflow_read'})
        exact=BasisMCP(qualification=True,specialist_qualification=True,
                       live_specialists={'orderflow_read'},http=dual)
        exact.initialized=True
        exact.tools['orderflow_read']={'inputSchema':{'properties':{k:{} for k in orderflow()},'required':[]}}
        exact.tools['market_derivatives']={'inputSchema':{'properties':{
            'symbol':{},'exchange':{},'market':{},'timeframe':{}},'required':[]}}
        exact._rpc=Mock(return_value={'structuredContent':{'synthetic':True}})
        with self.assertRaisesRegex(ContractError,'PRODUCTION_SPECIALIST_SCOPE'):
            exact.call('market_derivatives',{'symbol':'BTCUSDT','exchange':'binance',
                                             'market':'futures','timeframe':'1h'})
        exact._rpc.assert_not_called()


if __name__=='__main__':unittest.main()
